"""Ordered next moves use an isolated log and the role-map host transport."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import math
import os
import shlex
import subprocess
from pathlib import Path
from subprocess import CompletedProcess
from typing import cast, override
from unittest.mock import ANY, patch

from scripts.accounts import accounts, moves, next_moves, refusal_watch, refusals, role_map, test_refusal_watch as watch_tests
from scripts.accounts.home_test_support import clear_notes_directory_cache
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import conf, conf_fixture, machines
from scripts.lib.conf import UseConfiguredValue
from scripts.mac_test.mac_ssh_test_support import answer, hidden_exit_codes, real_exit_codes
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.production.showrunner_registry_test_support import scratch_showrunner_registry
from scripts.whoami import agent_accounts, note_file, run_out, usage_store
from scripts.whoami import quota_alert, quota_alert_test_support
from scripts.whoami.account_test_support import create_claude_account

NOW = datetime(2026, 10, 17, tzinfo=timezone.utc)
ACCOUNT_SETTINGS = """\
# whole: 1..
usage_stale_minutes=10
# whole: 1..
role_map_timeout_seconds=20
# whole: 1..
hold_default_minutes=40
# whole: 1..
half_point_pace_minutes=30
# whole: 1..
rate.lookback_minutes=60
# whole: 1..
rate.last_rise_reach_minutes=180
# whole: 1..
rate.restart_usage_report_delay_minutes=5
# whole: 1..
move.status_count=10
# whole: 1..
transcript_chunk_bytes=65536
# whole: 1..
refusal_reset_wait_minutes=20
codex_credit_accounts=none
notes_directory=~/notes
"""


class NextMovesTests(unittest.TestCase):
    home: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = self.home / "config"
        config.mkdir()
        _ = (config / "accounts.conf").write_text(ACCOUNT_SETTINGS, encoding="utf-8")
        conf_fixture.write_session_retries_fixture(config)
        _ = (config / "user_zone.conf").write_text("zone=UTC\n", encoding="utf-8")
        clear_notes_directory_cache()
        self.addCleanup(clear_notes_directory_cache)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "CONF_DIR": str(config), "HERDR_BIN": MISSING_HERDR_BIN,
        }, clear=True)))
        _ = cast(object, self.enterContext(scratch_showrunner_registry(self.home)))
        _ = self.enterContext(patch.object(quota_alert, "STATE", self.home / "quota_alert.json"))
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = self.enterContext(patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected ssh")))
        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", self.home / "pace.jsonl"))

    def update_accounts_settings(self, overrides: str) -> None:
        path = conf.path("accounts")
        lines = conf_fixture.config_lines(path.name, path.read_text(), overrides=overrides,
                                          settings=conf.settings, decimal=conf.decimal, explicit=True)
        _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @contextmanager
    def watch_fixture(self) -> Generator[watch_tests.RefusalWatchTests]:
        fixture = watch_tests.RefusalWatchTests()
        try:
            fixture.setUp()
            yield fixture
        finally:
            _ = fixture.doCleanups()

    def test_else_is_listed_and_old_entries_keep_their_format(self) -> None:
        entry = next_moves.add_next_move("showrunners", 1, "claude2", fallback_targets=("claude4",))
        self.assertEqual(next_moves.read_next_moves(), (entry,))
        self.assertEqual(next_moves.list_next_moves(), "showrunners 1: at 1% → claude2, else claude4")
        legacy = next_moves.ClaudeGroupMove("old", "units", 1, 0, "claude2", NOW)
        document = next_moves.encode_next_moves((legacy,))
        self.assertNotIn('"else"', document)
        self.assertEqual(next_moves.decode_next_moves(document), (legacy,))
        self.assertEqual(legacy.fallback_targets, ())

    def test_recovery_uses_the_first_scheduled_move_in_the_saved_family(self) -> None:
        claude = next_moves.ClaudeGroupMove("unit", "units", 0, 0, "claude2", NOW)
        codex = next_moves.WorkersMove("codex", 0, next_moves.CodexWorkersTarget("codex2"), NOW)
        switch = next_moves.WorkersMove("switch", 0, next_moves.WorkersToClaude(), NOW)
        queue = next_moves.decode_next_moves(next_moves.encode_next_moves((claude, switch, codex)))
        self.assertTrue(next_moves.has_same_family_move(queue, "units", "claude"))
        self.assertFalse(next_moves.has_same_family_move(queue, "workers", "claude"))
        self.assertFalse(next_moves.has_same_family_move(queue, "workers", "codex"))
        self.assertTrue(next_moves.has_same_family_move((claude, codex, switch), "workers", "codex"))

    def profile_entry(self, trigger: next_moves.ProfilePercent | next_moves.TargetReset) -> next_moves.ProfileNextMove:
        registry = self.home / "pilot.conf"
        registry.touch()
        return next_moves.ProfileNextMove("profile-fixture", registry, moves.ProfileMoveScope("unit"),
                                          moves.ProfileMoveTarget("sol", "high", "codex2"), "codex", trigger, NOW)

    def run_profile_queue(self, now: datetime) -> list[str]:
        return accounts.run_queued_profile_moves(now, account_config=conf.read("accounts"))

    def test_profile_percent_uses_the_saved_measure_and_runs_at_the_threshold(self) -> None:
        reset = NOW + timedelta(days=1)
        row = accounts.StatusRow("claude1", "claude", str(self.home / ".claude1"), "fixture@example.invalid",
                                 (), 9, reset, 0, "", False, NOW, agent_accounts.UsageReadOutcome.OK, NOW,
                                 fable_left_percent=3, fable_observation_time=accounts.FableObservationTime(NOW, reset))
        for measure in (next_moves.QuotaMeasure.ALL_MODELS, next_moves.QuotaMeasure.FABLE):
            with self.subTest(measure=measure):
                entry = replace(self.profile_entry(next_moves.ProfilePercent("claude1", 5, measure)), id=measure.value)
                next_moves.add_profile_next_move(entry)
                fresh = accounts.StatusReading((row,), (), (), timezone.utc, NOW)
                with (patch.object(accounts, "read_status", return_value=fresh) as status,
                      patch.object(accounts, "_run_queued_profile_move", return_value=CompletedProcess([], 0, "", "")) as run):
                    _ = self.run_profile_queue(NOW)
                    if measure is next_moves.QuotaMeasure.ALL_MODELS:
                        run.assert_not_called()
                        self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
                        status.return_value = replace(fresh, rows=(replace(row, weekly_left_percent=5),))
                        _ = self.run_profile_queue(NOW)
                    run.assert_called_once_with(entry)
                self.assertEqual(next_moves.read_profile_next_moves(), ())

    def test_profile_reset_runs_at_the_destination_reset(self) -> None:
        at = NOW + timedelta(minutes=15)
        entry = self.profile_entry(next_moves.TargetReset(at))
        next_moves.add_profile_next_move(entry)
        with patch.object(accounts, "_run_queued_profile_move", return_value=CompletedProcess([], 0, "", "")) as run:
            _ = self.run_profile_queue(NOW)
            run.assert_not_called()
            _ = self.run_profile_queue(at)
            run.assert_called_once_with(entry)
        self.assertEqual(next_moves.read_profile_next_moves(), ())

    def test_profile_percent_refuses_fable_from_codex(self) -> None:
        with self.assertRaisesRegex(next_moves.NextMoveError, "requires a Claude source"):
            _ = next_moves.ProfilePercent("codex1", 5, next_moves.QuotaMeasure.FABLE)

    def test_cancel_profile_move_keeps_the_account_entries(self) -> None:
        account = next_moves.ClaudeGroupMove("account", "units", 0, 0, "claude2", NOW)
        entry = self.profile_entry(next_moves.TargetReset(NOW))
        with next_moves.next_moves_lock():
            next_moves.write_next_moves((account,))
        next_moves.add_profile_next_move(entry)
        next_moves.cancel_profile_next_move(entry.registry, entry.id)
        self.assertEqual(next_moves.read_profile_next_moves(), ())
        self.assertEqual(next_moves.read_next_moves(), (account,))

    def test_profile_queue_survives_reload_and_legacy_edits(self) -> None:
        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)

        def run_profile(entry: next_moves.ProfileNextMove) -> CompletedProcess[str]:
            with moves.claim_profile_submission(entry.controller_request, "inputs", "preview-id", "{}",
                                                admission=next_moves.profile_queue_admission(entry)):
                self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
            return CompletedProcess([], 1, "", "")

        with patch.object(accounts, "_run_queued_profile_move", side_effect=run_profile):
            _ = self.run_profile_queue(NOW)
        saved = next_moves.next_moves_file().read_bytes()
        # Main treats a group it does not know as an opaque record.
        legacy_fields = next_moves.encode_profile_next_move(entry)
        self.assertEqual(legacy_fields.pop("kind"), "profile")
        with redirect_stderr(io.StringIO()) as notes:
            self.assertEqual(next_moves.decode_next_moves(json.dumps([legacy_fields])), ())
        self.assertIn("skipped entries for unknown groups 'profile-moves'", notes.getvalue())
        old_profile = next_moves.encode_profile_next_move(entry)
        self.assertEqual(old_profile.pop("registry_host"), role_map.ROLE_MAP_HOST)
        self.assertIs(old_profile.pop("scoped_receipt"), True)
        self.assertEqual(next_moves.decode_profile_next_move(json.dumps([old_profile])),
                         replace(entry, scoped_receipt=False))
        restarted = self.home / "restart" / "next_moves.json"
        restarted.parent.mkdir()
        _ = restarted.write_bytes(saved)
        account = next_moves.ClaudeGroupMove("account", "units", 0, 0, "claude2", NOW)
        with patch.object(next_moves, "next_moves_file", return_value=restarted):
            with next_moves.next_moves_lock():
                next_moves.write_next_moves((account,))
            self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
            with self.assertRaisesRegex(next_moves.NextMoveError, "has started"):
                next_moves.cancel_profile_next_move(entry.registry, entry.id)
            with patch.object(accounts, "_run_queued_profile_move", return_value=CompletedProcess([], 0, "", "")) as run:
                _ = self.run_profile_queue(NOW - timedelta(minutes=1))
                run.assert_called_once_with(entry)
            self.assertEqual(next_moves.read_profile_next_moves(), ())
            self.assertEqual(next_moves.read_next_moves(), (account,))

    def test_set_aside_profile_keys_survive_removal_of_an_earlier_row(self) -> None:
        account = next_moves.ClaudeGroupMove("account", "units", 0, 0, "claude2", NOW)
        profile = self.profile_entry(next_moves.TargetReset(NOW))
        invalid = next_moves.encode_profile_next_move(replace(profile, id="invalid-profile"))
        invalid["when"] = {"reset": "invalid date"}
        earlier = {**invalid, "id": "earlier-invalid-profile"}
        later = {**invalid, "id": "later-invalid-profile"}
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True)
        known = cast(list[dict[str, object]], json.loads(next_moves.encode_next_moves((account,))))
        _ = path.write_text(json.dumps([earlier, invalid, later, *known, next_moves.encode_profile_next_move(profile)]))
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(next_moves.read_next_moves(), (account,))
            self.assertEqual(next_moves.read_next_moves(), (account,))
        notices = errors.getvalue().splitlines()
        self.assertEqual(len(notices), 3)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(accounts.main(["next", "list"]), 0)
        self.assertEqual(output.getvalue().splitlines()[-3:], notices)
        first_key, selected_key, last_key = (line.rsplit(" ", 1)[-1].removesuffix(".") for line in notices)
        self.assertEqual(len({first_key, selected_key, last_key}), 3)
        self.assertEqual(next_moves.read_profile_next_moves(), (profile,))
        with next_moves.next_moves_lock():
            next_moves.write_next_moves((account,))
        self.assertIn(invalid, cast(list[dict[str, object]], json.loads(path.read_text())))
        with redirect_stdout(io.StringIO()) as output:
            for key in (first_key, selected_key):
                self.assertEqual(accounts.main(["next", "remove", "profile-moves", key]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            f"removed profile-moves {first_key}", f"removed profile-moves {selected_key}",
        ])
        self.assertEqual(next_moves.read_next_moves(), (account,))
        self.assertEqual(next_moves.read_profile_next_moves(), (profile,))
        stored = cast(list[dict[str, object]], json.loads(path.read_text()))
        self.assertNotIn(earlier, stored)
        self.assertNotIn(invalid, stored)
        self.assertIn(later, stored)

    def test_removing_a_set_aside_profile_clears_one_notice_marker(self) -> None:
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True)
        invalid = {"kind": "profile", "id": "invalid-profile"}
        both = json.dumps([invalid, invalid])
        _ = path.write_text(both, encoding="utf-8")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(next_moves.read_next_moves(), ())
        first, second = errors.getvalue().splitlines()
        self.assertEqual(first, second)
        key = first.rsplit(" ", 1)[-1].removesuffix(".")
        notices = path.with_suffix(".profile-notices")
        self.assertEqual(sorted(item.name for item in notices.iterdir()), [f"{key}-1", f"{key}-2"])

        next_moves.remove_set_aside_profile(key)

        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [invalid])
        self.assertEqual([item.name for item in notices.iterdir()], [f"{key}-1"])
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(next_moves.read_next_moves(), ())
            self.assertEqual(errors.getvalue(), "")
            _ = path.write_text(both, encoding="utf-8")
            self.assertEqual(next_moves.read_next_moves(), ())
        self.assertEqual(errors.getvalue().splitlines(), [first])

    def test_remote_next_list_shows_the_profile_warning_without_recording_a_notice(self) -> None:
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True)
        invalid = {"kind": "profile", "id": "invalid-profile"}
        _ = path.write_text(json.dumps([invalid]), encoding="utf-8")

        def remote(arguments: tuple[str, ...]) -> str:
            with (patch.object(role_map, "is_role_map_host", return_value=True),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(accounts.main(list(arguments)), 0)
            self.assertEqual(errors.getvalue(), "")
            return output.getvalue()

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote) as transport):
            listed = next_moves.list_next_moves()
        transport.assert_called_once_with(("next", "list"))
        self.assertIn("next: set aside profile row ", listed)
        self.assertIn("Remove it with next remove profile-moves ", listed)
        self.assertFalse(path.with_suffix(".profile-notices").exists())
        with redirect_stderr(io.StringIO()) as warning:
            self.assertEqual(next_moves.read_next_moves(), ())
        self.assertEqual(listed.splitlines()[-1], warning.getvalue().strip())
        self.assertEqual(next_moves.list_next_moves(), listed)

    def test_next_add_leaves_set_aside_warnings_for_the_list(self) -> None:
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps([{"kind": "profile", "id": "invalid-profile"}]), encoding="utf-8")
        note = note_file.note_path("claude2")
        note.parent.mkdir(parents=True)
        _ = note.write_text("---\nlogin: fixture@example.invalid\n---\n", encoding="utf-8")

        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(accounts.main(["next", "add", "units", "25", "claude2"]), 0)
        self.assertEqual(output.getvalue().strip(), "units 1: at 25% → claude2")
        self.assertEqual(errors.getvalue(), "")
        self.assertFalse(path.with_suffix(".profile-notices").exists())
        self.assertIn("next: set aside profile row ", next_moves.list_next_moves())

    def test_next_remove_reports_bad_positions_and_keys_with_remove_usage(self) -> None:
        for group, key, message in (
            ("units", "0", "position must be a positive integer"),
            ("profile-moves", "bad-key", "use a profile row key from next list"),
        ):
            with self.subTest(group=group):
                with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as failure:
                    _ = accounts.main(["next", "remove", group, key])
                self.assertEqual(failure.exception.code, 2)
                *usage, error = errors.getvalue().splitlines()
                self.assertIn(" next remove ", usage[0])
                self.assertTrue(" ".join(usage).endswith("GROUP POSITION_OR_KEY"))
                self.assertTrue(error.endswith(message))
        self.assertFalse(next_moves.next_moves_file().exists())

    def test_duplicate_profile_rows_do_not_block_account_or_profile_moves(self) -> None:
        account = next_moves.ClaudeGroupMove("account", "units", 0, 0, "claude2", NOW)
        profile = self.profile_entry(next_moves.TargetReset(NOW))
        current = next_moves.encode_profile_next_move(profile)
        duplicate = next_moves.encode_profile_next_move(replace(profile, target=replace(profile.target, effort="low")))
        collision = next_moves.encode_profile_next_move(replace(profile, id=account.id))
        account_row = cast(list[dict[str, object]], json.loads(next_moves.encode_next_moves((account,))))[0]
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True)

        for index, rows in enumerate(([collision, account_row], [account_row, collision])):
            with self.subTest(first=rows[0]["kind"] if "kind" in rows[0] else "account"):
                _ = path.write_text(json.dumps([*rows, current, duplicate]))
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(next_moves.read_next_moves(), (account,))
                self.assertEqual(len(errors.getvalue().splitlines()), 2 if index == 0 else 0)
                self.assertEqual(next_moves.read_profile_next_moves(), (profile,))
                with next_moves.next_moves_lock():
                    next_moves.write_next_moves(())
                self.assertEqual(next_moves.read_profile_next_moves(), (profile,))
                stored = cast(list[dict[str, object]], json.loads(path.read_text()))
                self.assertEqual([row["entry"] for row in stored if row.get("kind") == "duplicate-profile"],
                                 [collision, duplicate])

    def test_same_profile_id_runs_and_cancels_each_scope_separately(self) -> None:
        first = self.profile_entry(next_moves.TargetReset(NOW))
        second = replace(first, scope=moves.ProfileMoveScope("producer"))
        next_moves.add_profile_next_move(first)
        next_moves.add_profile_next_move(second)
        next_moves.add_profile_next_move(first)
        self.assertEqual(next_moves.read_profile_next_moves(), (first, second))
        self.assertNotEqual(first.controller_request, second.controller_request)

        def run(entry: next_moves.ProfileNextMove) -> CompletedProcess[str]:
            if entry == first:
                next_moves.cancel_profile_next_move(second.registry, second.controller_request)
            return CompletedProcess([], 0, "", "")

        with patch.object(accounts, "_run_queued_profile_move", side_effect=run) as controller:
            self.assertEqual(self.run_profile_queue(NOW), ["unit: ran profile move to codex2"])
            controller.assert_called_once_with(first)
        self.assertEqual(next_moves.read_profile_next_moves(include_finished=True),
                         (replace(first, outcome="completed"), replace(second, outcome="cancelled")))

        another = replace(first, id="another-fixture")
        other_scope = replace(another, scope=second.scope)
        next_moves.add_profile_next_move(another)
        next_moves.add_profile_next_move(other_scope)
        with patch.object(accounts, "_run_queued_profile_move",
                          return_value=CompletedProcess([], 0, "", "")) as controller:
            self.assertEqual(self.run_profile_queue(NOW), ["unit: ran profile move to codex2",
                                                           "producer: ran profile move to codex2"])
            self.assertEqual([call.args[0] for call in controller.call_args_list], [another, other_scope])

    def test_profile_receipt_resumes_after_the_percent_trigger_clears(self) -> None:
        entry = self.profile_entry(next_moves.ProfilePercent("claude1", 5, next_moves.QuotaMeasure.ALL_MODELS))
        next_moves.add_profile_next_move(entry)
        with moves.claim_profile_submission(entry.controller_request, "inputs", "preview-id", "{}",
                                            admission=next_moves.profile_queue_admission(entry)):
            pass
        self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
        self.assertEqual(next_moves.profile_next_move_status(), (replace(entry, started=True),))
        with self.assertRaisesRegex(next_moves.NextMoveError, "has started"):
            next_moves.cancel_profile_next_move(entry.registry, entry.id)
        with (patch.object(accounts, "read_status", side_effect=AssertionError("The receipt needs no quota.")),
              patch.object(accounts, "_run_queued_profile_move", return_value=CompletedProcess([], 0, "", "")) as run):
            self.assertEqual(self.run_profile_queue(NOW), ["unit: ran profile move to codex2"])
            run.assert_called_once_with(entry)

    def test_profile_admission_locks_queue_before_move_claim(self) -> None:
        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)
        queue_lock = next_moves.next_moves_lock
        claim_lock = moves.claim_lock
        events: list[str] = []

        @contextmanager
        def queue() -> Generator[None]:
            events.append("queue")
            with queue_lock():
                yield

        @contextmanager
        def claim() -> Generator[None]:
            events.append("claim")
            with claim_lock():
                yield

        with (patch.object(next_moves, "next_moves_lock", queue), patch.object(moves, "claim_lock", claim),
              moves.claim_profile_submission(entry.controller_request, "inputs", "preview-id", "{}",
                                             admission=next_moves.profile_queue_admission(entry))):
            self.assertEqual(events, ["queue", "claim"])
        self.assertEqual(events, ["queue", "claim", "claim"])

    def test_profile_queue_cancels_before_admission_and_records_a_refusal(self) -> None:
        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)

        def cancel_before_admission(request: next_moves.ProfileNextMove) -> CompletedProcess[str]:
            self.assertEqual(request, entry)
            next_moves.cancel_profile_next_move(request.registry, request.id)
            with self.assertRaisesRegex(next_moves.NextMoveError, "cancelled"):
                with next_moves.profile_queue_admission(request):
                    self.fail("The cancelled controller obtained admission.")
            return CompletedProcess([], 3, "", "The move was cancelled.")

        with patch.object(accounts, "_run_queued_profile_move", side_effect=cancel_before_admission):
            self.assertEqual(self.run_profile_queue(NOW), [])
        refused = replace(entry, id="refused-profile")
        next_moves.add_profile_next_move(refused)
        with patch.object(accounts, "_run_queued_profile_move",
                          return_value=CompletedProcess([], 3, "", "The registry is no longer configured.")) as controller:
            self.assertEqual(self.run_profile_queue(NOW), ["unit: The registry is no longer configured."])
            self.assertEqual(self.run_profile_queue(NOW), [])
            controller.assert_called_once_with(refused)
        records = next_moves.read_profile_next_moves(include_finished=True)
        self.assertEqual(records, (replace(entry, outcome="cancelled"),
                                   replace(refused, outcome="refused", reason="The registry is no longer configured.")))

    def test_due_profile_move_retries_when_capacity_or_a_staff_slot_is_unavailable(self) -> None:
        from scripts.lib import models_registry
        from scripts.production import staff

        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)
        ready = accounts.PickReason(entry.target.account, accounts.NoWindow(), accounts.NoWindow(), "ready", True)
        settings = models_registry.LaunchSettings("codex", "sol", "high", "")
        snapshot = models_registry.ReadOnlyProfileSnapshot(entry.registry, "", (), frozen_catalog=True)

        def run_local(request: next_moves.ProfileNextMove) -> CompletedProcess[str]:
            command = ["run-queued-profile", request.id]
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                status = accounts.main(command)
            return CompletedProcess(command, status, output.getvalue(), errors.getvalue())

        with (patch.object(moves, "is_profile_pilot_registry", return_value=True),
              patch.object(next_moves, "profile_registry_host", return_value=entry.registry_host),
              patch.object(models_registry, "preview_snapshot", return_value=snapshot),
              patch.object(models_registry, "requested_model", return_value=settings),
              patch.object(accounts, "scheduled_profile_destination", return_value=ready.label),
              patch.object(accounts, "_profile_reset_usage_ready", return_value=True),
              patch.object(accounts, "_run_queued_profile_move", side_effect=run_local),
              patch.object(accounts, "profile_account_capacity", side_effect=[
                  accounts.ProfileAccountCapacity("", ()), accounts.ProfileAccountCapacity(ready.label, (ready,))]),
              patch.object(accounts, "preview_move", side_effect=staff.StaffSlotBusy("Fixture row is busy."))):
            reason = ("codex2: no capacity for sol. To see the accounts, run `agents status`. "
                      + "Then move again with a different account.")
            self.assertEqual(self.run_profile_queue(NOW), [f"unit: {reason}"])
            self.assertEqual(next_moves.read_profile_next_moves(), (replace(entry, reason=reason),))
            self.assertEqual(self.run_profile_queue(NOW), ["unit: Fixture row is busy."])
            self.assertEqual(next_moves.read_profile_next_moves(), (replace(entry, reason="Fixture row is busy."),))

    def test_installed_registry_schedules_a_role_but_no_member(self) -> None:
        from scripts.lib import models_registry

        entry = self.profile_entry(next_moves.TargetReset(NOW))
        with patch.object(models_registry, "DEFAULT_PATH", entry.registry):
            with self.assertRaisesRegex(next_moves.NextMoveError, "cannot open this registry"):
                next_moves.add_profile_next_move(replace(entry, scope=moves.ProfileMoveScope("unit", "gomez")))
            next_moves.add_profile_next_move(entry)
        self.assertEqual(next_moves.read_profile_next_moves(), (entry,))

    def test_profile_queue_saves_the_last_reason_and_clears_it_on_later_passes(self) -> None:
        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)
        failed = CompletedProcess([], 1, "", "Fixture diagnostic.\n  Fixture pending reason. \n\n")
        quiet = CompletedProcess([], 1, "", " \n")
        done = CompletedProcess([], 0, "", "Fixture success diagnostic.\n")
        with patch.object(accounts, "_run_queued_profile_move", side_effect=[failed, quiet, failed, done]):
            self.assertEqual(self.run_profile_queue(NOW), ["unit: Fixture pending reason."])
            self.assertEqual(next_moves.read_profile_next_moves(), (replace(entry, reason="Fixture pending reason."),))
            self.assertEqual(self.run_profile_queue(NOW), ["unit: The profile move is pending."])
            self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
            _ = self.run_profile_queue(NOW)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(accounts.main(["run-queued-profiles", entry.controller_request]), 0)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
            self.assertEqual(self.run_profile_queue(NOW), ["unit: ran profile move to codex2"])
        self.assertEqual(next_moves.read_profile_next_moves(include_finished=True), (replace(entry, outcome="completed"),))

    def test_profile_cancel_clears_the_pending_reason(self) -> None:
        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)
        with next_moves.next_moves_lock():
            next_moves.update_profile_next_move(entry, replace(entry, reason="Fixture quota error."))

        next_moves.cancel_profile_next_move(entry.registry, entry.controller_request)

        self.assertEqual(next_moves.read_profile_next_moves(include_finished=True),
                         (replace(entry, outcome="cancelled"),))
        with self.assertRaisesRegex(next_moves.NextMoveError, "^The queued move was cancelled[.]$"):
            next_moves.add_profile_next_move(entry)

    def test_profile_queue_retries_only_a_typed_stale_preview(self) -> None:
        from types import SimpleNamespace

        from scripts.agents import set_model
        from scripts.lib import models_registry

        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)
        settings = models_registry.LaunchSettings("codex", "sol", "high", "")
        snapshot = models_registry.ReadOnlyProfileSnapshot(entry.registry, "", (), frozen_catalog=True)
        ready = accounts.PickReason(entry.target.account, accounts.NoWindow(), accounts.NoWindow(), "ready", True)
        preview = {"preview_id": "first-preview", "eligible": True, "profile": {"family": "codex"}, "reason": ""}
        first = SimpleNamespace(preview=preview)
        changed = SimpleNamespace(preview={**preview, "preview_id": "changed-preview"})
        reason = str(moves.StaleProfilePreview())

        with (patch.object(moves, "is_profile_pilot_registry", return_value=True),
              patch.object(next_moves, "profile_registry_host", return_value=entry.registry_host),
              patch.object(models_registry, "preview_snapshot", return_value=snapshot),
              patch.object(models_registry, "requested_model", return_value=settings),
              patch.object(accounts, "scheduled_profile_destination", return_value=ready.label),
              patch.object(accounts, "_profile_reset_usage_ready", return_value=True),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity(ready.label, (ready,))),
              patch.object(set_model, "_prepare_profile_move", side_effect=[first, changed, first, ValueError(reason)]),
              redirect_stderr(io.StringIO()) as errors):
            command = ["run-queued-profile", entry.controller_request]
            self.assertEqual(accounts.main(command), 1)
            self.assertEqual(accounts.main(command), 3)
        self.assertEqual(errors.getvalue().splitlines(), [reason, reason])
        self.assertIsNone(moves.profile_submission_for_request(entry.controller_request))

    def test_profile_destination_retries_read_failure_and_refuses_a_removed_note(self) -> None:
        from scripts.lib import models_registry

        entry = self.profile_entry(next_moves.TargetReset(NOW))
        next_moves.add_profile_next_move(entry)
        settings = models_registry.LaunchSettings("codex", "sol", "high", "")
        snapshot = models_registry.ReadOnlyProfileSnapshot(entry.registry, "", (), frozen_catalog=True)

        def run_local(request: next_moves.ProfileNextMove) -> CompletedProcess[str]:
            command = ["run-queued-profile", request.id]
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                status = accounts.main(command)
            return CompletedProcess(command, status, output.getvalue(), errors.getvalue())

        note = note_file.note_path(entry.target.account)
        read = Path.read_text

        def cannot_read_note(path: Path, *args: str, **kwargs: str) -> str:
            if path == note:
                raise OSError("Fixture account note read failed.")
            return read(path, *args, **kwargs)

        with (patch.object(moves, "is_profile_pilot_registry", return_value=True),
              patch.object(next_moves, "profile_registry_host", return_value=entry.registry_host),
              patch.object(models_registry, "preview_snapshot", return_value=snapshot),
              patch.object(models_registry, "requested_model", return_value=settings),
              patch.object(accounts, "_profile_reset_usage_ready") as reset,
              patch.object(accounts, "profile_account_capacity") as capacity,
              patch.object(accounts, "_run_queued_profile_move", side_effect=run_local)):
            with patch.object(Path, "read_text", cannot_read_note):
                reason = f"accounts: could not read {note}: Fixture account note read failed."
                self.assertEqual(self.run_profile_queue(NOW), [f"unit: {reason}"])
            (pending,) = next_moves.read_profile_next_moves()
            self.assertIn("Fixture account note read failed.", pending.reason)
            self.assertEqual(len(self.run_profile_queue(NOW)), 1)
            reset.assert_not_called()
            capacity.assert_not_called()
        self.assertEqual(next_moves.read_profile_next_moves(), ())
        (record,) = next_moves.read_profile_next_moves(include_finished=True)
        self.assertEqual(record.outcome, "refused")
        self.assertIn("codex2", record.reason)

    def test_profile_launch_retries_claude_note_read_errors_at_each_check(self) -> None:
        from scripts.lib import models_registry

        original = self.profile_entry(next_moves.TargetReset(NOW))
        entry = replace(original, family="claude", target=moves.ProfileMoveTarget("sonnet", "high", "claude2"))
        next_moves.add_profile_next_move(entry)
        settings = models_registry.LaunchSettings("claude", "sonnet", "high", "")
        snapshot = models_registry.ReadOnlyProfileSnapshot(entry.registry, "", (), frozen_catalog=True)
        preferred = accounts.PickReason(entry.target.account, accounts.NoWindow(), accounts.NoWindow(), "ready", True)
        preview = {"preview_id": "fixture-preview", "eligible": True, "profile": {"family": "claude"}, "reason": ""}
        note = note_file.note_path(entry.target.account)
        note.parent.mkdir(parents=True)
        _ = note.write_text("---\nlogin: fixture@example.invalid\n---\n", encoding="utf-8")
        directory = accounts.account_dir(entry.target.account)
        directory.mkdir()
        _ = agent_accounts.claude_config_file(directory).write_text(
            json.dumps({"oauthAccount": {"emailAddress": "fixture@example.invalid"}}), encoding="utf-8")
        read = Path.read_text
        fail_at = 0
        note_reads = 0

        def cannot_read_note(path: Path, *args: str, **kwargs: str) -> str:
            nonlocal note_reads
            if path == note:
                note_reads += 1
                if note_reads == fail_at:
                    raise OSError("Fixture account note read failed.")
            return read(path, *args, **kwargs)

        def apply(*_args: object, **_kwargs: object) -> None:
            with patch.object(Path, "read_text", cannot_read_note):
                _ = accounts.check_profile_switch_account("claude", entry.target.account)

        def run_local(request: next_moves.ProfileNextMove) -> CompletedProcess[str]:
            command = ["run-queued-profile", request.controller_request]
            with redirect_stderr(io.StringIO()) as errors:
                status = accounts.main(command)
            return CompletedProcess(command, status, "", errors.getvalue())

        reason = f"accounts: could not read {note}: Fixture account note read failed."
        with (patch.object(moves, "is_profile_pilot_registry", return_value=True),
              patch.object(next_moves, "profile_registry_host", return_value=entry.registry_host),
              patch.object(models_registry, "preview_snapshot", return_value=snapshot),
              patch.object(models_registry, "requested_model", return_value=settings),
              patch.object(accounts, "_profile_reset_usage_ready", return_value=True),
              patch.object(accounts, "profile_account_capacity",
                           return_value=accounts.ProfileAccountCapacity(preferred.label, (preferred,))),
              patch.object(accounts, "preview_move", return_value=preview),
              patch.object(accounts, "apply_move", side_effect=apply) as launch,
              patch.object(accounts, "check_claude_launch_credit"),
              patch.object(accounts, "_move_target_login_end", side_effect=AssertionError("Unexpected token read.")),
              patch.object(accounts, "_run_queued_profile_move", side_effect=run_local)):
            for fail_at in (1, 2):
                with self.subTest(fail_at=fail_at):
                    note_reads = 0
                    self.assertEqual(self.run_profile_queue(NOW), [f"unit: {reason}"])
                    self.assertEqual(note_reads, fail_at)
                    self.assertEqual(next_moves.read_profile_next_moves(), (replace(entry, reason=reason),))
            self.assertEqual(launch.call_count, 2)

    def test_profile_sign_in_refuses_a_login_that_resolves_to_another_account(self) -> None:
        login = "fixture@example.invalid"
        note_file.notes_dir().mkdir()
        for label in ("claude2", "claude4"):
            _ = note_file.note_path(label).write_text(f"---\nlogin: {login}\n---\n", encoding="utf-8")
        directory = accounts.account_dir("claude4")
        directory.mkdir()
        _ = agent_accounts.claude_config_file(directory).write_text(
            json.dumps({"oauthAccount": {"emailAddress": login}}), encoding="utf-8")
        destination = accounts.NamedAccount("claude4", directory)
        self.assertEqual(accounts.account_identity(directory), agent_accounts.NumberedAccount("claude2", directory, login))
        with patch.object(accounts, "_move_target_login_end", return_value=agent_accounts.LoginEndKnown(NOW + timedelta(days=1))) as token:
            live = accounts.move_target_sign_in(destination, NOW)
            profile = accounts.move_target_sign_in(destination, NOW, profile_move=True)
        self.assertIsInstance(live, accounts.MoveRefused)
        self.assertEqual(profile, live)
        token.assert_not_called()

    def test_remote_profile_edits_go_to_the_queue_host(self) -> None:
        entry = replace(self.profile_entry(next_moves.TargetReset(NOW)), registry_host="registry-fixture")

        def ssh(arguments: tuple[str, ...]) -> str:
            with (patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(Path, "is_file", side_effect=AssertionError("The registry is on the other host.")),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(accounts.main(list(arguments)), 0)
            return output.getvalue()

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=ssh) as remote):
            next_moves.add_profile_next_move(entry)
            self.assertEqual(next_moves.profile_next_move_status(), (entry,))
            next_moves.cancel_profile_next_move(entry.registry, entry.id, registry_host=entry.registry_host)
        self.assertEqual([call.args[0][0] for call in remote.call_args_list],
                         ["next-profile-write", "next-profile-read", "next-profile-cancel"])
        self.assertEqual(next_moves.read_profile_next_moves(include_finished=True), (replace(entry, outcome="cancelled"),))

    def test_remote_profile_runs_on_its_registry_host_and_reuses_its_admission(self) -> None:
        entry = replace(self.profile_entry(next_moves.ProfilePercent("claude1", 5, next_moves.QuotaMeasure.ALL_MODELS)),
                        registry_host="registry-fixture")
        row = accounts.StatusRow("claude1", "claude", str(self.home / ".claude1"), "", (), 5, NOW + timedelta(days=1),
                                 0, "", False, NOW, agent_accounts.UsageReadOutcome.OK, NOW)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, NOW)
        authority_store = moves.store_file()
        registry_store = self.home / "registry-host" / "moves.jsonl"
        remote_results: list[bool] = []
        self.update_accounts_settings("role_map_timeout_seconds=5\n")
        config = conf.read("accounts")

        def ssh(arguments: tuple[str, ...]) -> str:
            with (patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(moves, "store_file", return_value=authority_store),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(accounts.main(list(arguments)), 0)
            return output.getvalue()

        def apply(request: next_moves.ProfileNextMove) -> bool:
            self.assertEqual(request.registry_host, entry.registry_host)
            self.assertEqual(os.environ[moves.PROFILE_PILOT_REGISTRY_ENV], str(entry.registry))
            self.assertEqual(os.environ["MODELS_CONFIG_FILE"], str(entry.registry))
            with moves.claim_profile_submission(
                    request.controller_request, "inputs", "preview-id", "{}",
                    admission=next_moves.profile_queue_admission(request)):
                admitted, = next_moves.read_profile_next_moves()
                self.assertTrue(admitted.started)
                remote_results.append(request.started)
            return request.started

        def run(command: list[str], *, env: dict[str, str] | None = None, **_options: object) -> CompletedProcess[str]:
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                if command[0] == "ssh":
                    self.assertEqual(command[-2], entry.registry_host)
                    with (patch.object(role_map, "is_role_map_host", return_value=False),
                          patch.object(machines, "this_machine", return_value=entry.registry_host),
                          patch.object(moves, "store_file", return_value=registry_store)):
                        status = accounts.main(shlex.split(command[-1])[2:])
                else:
                    assert env is not None
                    with patch.dict(os.environ, env):
                        status = accounts.main(command[2:])
            return CompletedProcess(command, status, output.getvalue(), errors.getvalue())

        with (patch.object(role_map, "ssh_role_map", side_effect=ssh),
              patch.object(accounts, "read_status", return_value=reading) as status,
              patch.object(accounts, "_apply_queued_profile_move", side_effect=apply),
              patch.object(subprocess, "run", side_effect=run), real_exit_codes(),
              patch.object(conf, "read", return_value=config)):
            next_moves.add_profile_next_move(entry)
            _ = accounts.run_queued_profile_moves(NOW, account_config=config)
            self.assertEqual(remote_results, [False])
            self.assertIsNone(moves.profile_submission_for_request(entry.controller_request))
            with self.assertRaisesRegex(next_moves.NextMoveError, "has started"):
                next_moves.cancel_profile_next_move(entry.registry, entry.id, registry_host=entry.registry_host)
            status.side_effect = AssertionError("An admitted move does not need a quota reading.")
            self.assertEqual(accounts.run_queued_profile_moves(NOW, account_config=config),
                             ["unit: ran profile move to codex2"])
        self.assertEqual(remote_results, [False, True])
        self.assertEqual(next_moves.read_profile_next_moves(include_finished=True),
                         (replace(entry, started=True, outcome="completed"),))

    def test_a_profile_move_that_fails_on_the_mac_saves_no_receipt(self) -> None:
        """SSH ends with 0 for a move that failed on the Mac."""
        entry = replace(self.profile_entry(next_moves.TargetReset(NOW)), registry_host="mac", started=True)
        with patch.object(role_map, "is_role_map_host", return_value=True):
            next_moves.add_profile_next_move(entry)
            for reply, reason in ((answer(1, "", "the quota is unavailable\n"), "the quota is unavailable"),
                                  (CompletedProcess(["ssh"], 0, "", ""), "The Mac printed no exit code.")):
                with self.subTest(reason=reason), hidden_exit_codes(), patch.object(subprocess, "run", return_value=reply):
                    _ = accounts.run_queued_profile_moves(NOW, account_config=conf.read("accounts"))
                saved, = next_moves.read_profile_next_moves()
                self.assertEqual(saved.outcome, entry.outcome)
                self.assertIn(reason, saved.reason)

    def test_legacy_log_defaults_to_all_models_and_fable_round_trips(self) -> None:
        legacy = {"id": "old", "group": "units", "at_percent": 7, "to": "claude2", "added_at": NOW.isoformat()}
        old, = next_moves.decode_next_moves(json.dumps([legacy]))
        assert isinstance(old, next_moves.ClaudeGroupMove)
        self.assertIs(old.measure, next_moves.QuotaMeasure.ALL_MODELS)
        fable = next_moves.add_next_move("producers", 4.5, "claude4", measure=next_moves.QuotaMeasure.FABLE)
        self.assertIn('"measure": "fable"', next_moves.encode_next_moves((fable,)))
        self.assertEqual(next_moves.read_next_moves(), (fable,))
        with self.assertRaisesRegex(next_moves.NextMoveError, "measure must be"):
            _ = next_moves.decode_next_moves(json.dumps([{**legacy, "measure": "weekly"}]))

    def test_worker_choices_keep_the_saved_worker_target_format(self) -> None:
        legacy = {"id": "legacy", "group": "workers", "at_percent": 7, "to": "claude", "added_at": NOW.isoformat()}
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps([legacy]), encoding="utf-8")
        old, = next_moves.read_next_moves()
        self.assertEqual(old, next_moves.WorkersMove("legacy", 7, next_moves.WorkersToClaude(), NOW))

        claude = next_moves.add_next_move("workers", 2.5, "claude2")
        codex = next_moves.set_first_next_move("workers", 1, "codex2")
        self.assertEqual(next_moves.read_next_moves(), (codex, claude))
        self.assertEqual(claude, next_moves.WorkersMove(claude.id, 2.5,
            next_moves.WorkersToClaude(next_moves.ClaudeWorkersTarget("claude2")), claude.added_at))
        self.assertEqual(codex, next_moves.WorkersMove(codex.id, 1, next_moves.CodexWorkersTarget("codex2"), codex.added_at))

    def test_signed_zero_formats_as_zero_for_both_measures(self) -> None:
        signed_zero = float("-0")
        self.assertEqual(next_moves.format_next_move_threshold(signed_zero, next_moves.QuotaMeasure.ALL_MODELS), "0%")
        self.assertEqual(next_moves.format_next_move_threshold(signed_zero, next_moves.QuotaMeasure.FABLE), "0% Fable")

    def test_producers_have_an_independent_next_move_list(self) -> None:
        runner = next_moves.add_next_move("showrunners", 1, "claude2")
        producer = next_moves.add_next_move("producers", 2, "claude3")
        self.assertEqual(next_moves.read_next_moves(), (runner, producer))
        self.assertIn("producers 1: at 2% → claude3", next_moves.list_next_moves())
        next_moves.remove_next_move("producers", next_moves.FIRST_GROUP_POSITION)
        self.assertEqual(next_moves.read_next_moves(), (runner,))

    def test_unknown_groups_keep_known_moves_readable_and_survive_an_edit(self) -> None:
        unit = next_moves.ClaudeGroupMove("unit", "units", 1, 0, "claude2", NOW)
        runner = next_moves.ClaudeGroupMove("runner", "showrunners", 1, 0, "claude2", NOW)
        future = {"id": "future", "group": "future-role", "hold_mode": "future-mode", "to": "future-account"}
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        known = cast(list[dict[str, object]], json.loads(next_moves.encode_next_moves((unit, runner))))
        _ = path.write_text(json.dumps([known[0], future, known[1]]))

        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(next_moves.read_next_moves(), (unit, runner))
        self.assertEqual(errors.getvalue().splitlines(), ["next: anomaly: skipped entries for unknown groups 'future-role'"])

        with redirect_stderr(io.StringIO()):
            next_moves.remove_next_move("units", next_moves.FIRST_GROUP_POSITION)
            self.assertEqual(next_moves.read_next_moves(), (runner,))
        self.assertIn(future, cast(list[dict[str, object]], json.loads(path.read_text())))

    def test_workers_keep_their_existing_target_form(self) -> None:
        with self.assertRaisesRegex(next_moves.NextMoveError, "workers entries cannot use --else"):
            _ = next_moves.add_next_move("workers", 1, "codex2", fallback_targets=("claude4",))
        with self.assertRaisesRegex(next_moves.NextMoveError, "workers entries cannot use a Fable measure"):
            _ = next_moves.add_next_move("workers", 1, "claude2", measure=next_moves.QuotaMeasure.FABLE)
        self.assertEqual(next_moves.read_next_moves(), ())

    def test_cli_add_and_mac_forward_keep_the_ordered_fallback(self) -> None:
        with (patch.object(accounts, "claude_account_dir", return_value=self.home / ".claude2") as checked,
              redirect_stdout(io.StringIO())):
            self.assertEqual(accounts.main(["next", "add", "showrunners", "1", "claude2", "--else", "claude4"]), 0)
        self.assertEqual([call.args[0] for call in checked.call_args_list], ["claude2", "claude4"])
        entry, = next_moves.read_next_moves()
        assert isinstance(entry, next_moves.ClaudeGroupMove)
        self.assertEqual(entry.fallback_targets, ("claude4",))

        def remote(arguments: tuple[str, ...]) -> str:
            self.assertEqual(arguments[0], "next-write")
            forwarded, = next_moves.decode_next_moves(arguments[1])
            assert isinstance(forwarded, next_moves.ClaudeGroupMove)
            self.assertEqual((forwarded.to, forwarded.fallback_targets), ("claude2", ("claude4",)))
            return arguments[1]

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote)):
            forwarded = next_moves.add_next_move("showrunners", 1, "claude2", fallback_targets=("claude4",))
        self.assertEqual(next_moves.decode_next_moves(next_moves.encode_next_moves((forwarded,))), (forwarded,))
        self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_due_entry_uses_the_first_target_when_both_have_room(self) -> None:
        for group in ("units", "showrunners"):
            with self.subTest(group=group), self.watch_fixture() as fixture:
                _ = fixture.groups(showrunners="claude1")
                _ = fixture.owner("member", host="unit" if group == "units" else "herdr")
                fixture.reading(watch_tests.TARGET_LOGIN, 80)
                entry = next_moves.add_next_move(group, 1, "claude2", fallback_targets=("claude3",))
                lines = refusal_watch.run_auto_moves(watch_tests.NOW)
                self.assertTrue(any("to claude2" in line for line in lines))
                self.assertEqual([call.target for call in fixture.moves.calls], ["claude2"])
                self.assertEqual(next_moves.read_next_moves(), ())
                self.assertIn("auto: " + entry.id, accounts.roles_history_file().read_text())
                self.assertEqual(fixture.notifications, [])

    def test_zero_percent_entry_waits_until_the_source_has_no_quota(self) -> None:
        with self.watch_fixture() as fixture:
            _ = fixture.groups()
            _ = fixture.owner("unit", host="unit")
            fixture.reading(watch_tests.SOURCE_LOGIN, 0.5)
            fixture.reading(watch_tests.TARGET_LOGIN, 80)
            entry = next_moves.set_first_next_move("units", 0, "claude2")

            _ = refusal_watch.run_auto_moves(watch_tests.NOW)
            self.assertEqual(next_moves.read_next_moves(), (entry,))
            self.assertEqual(fixture.moves.calls, [])

            fixture.reading(watch_tests.SOURCE_LOGIN, 0)
            _ = refusal_watch.run_auto_moves(watch_tests.NOW)
            self.assertEqual([call.target for call in fixture.moves.calls], ["claude2"])
            self.assertEqual(next_moves.read_next_moves(), ())

    def test_due_entry_uses_else_for_each_blocked_first_target(self) -> None:
        for cause in ("low", "zero", "stale", "missing reading", "refusal", "login", "missing account"):
            with self.subTest(cause=cause), self.watch_fixture() as fixture:
                _ = fixture.groups()
                _ = fixture.owner("unit", host="unit")
                fixture.reading(watch_tests.TARGET_LOGIN, 80)
                if cause in ("low", "zero", "stale"):
                    fixture.reading("main@example.invalid", 1 if cause == "low" else 0 if cause == "zero" else 80,
                                    at=watch_tests.NOW - timedelta(minutes=11) if cause == "stale" else watch_tests.NOW)
                elif cause == "missing reading":
                    saved = usage_store.load()
                    del saved[usage_store.key("Claude", "main@example.invalid")]
                    usage_store.write(saved)
                elif cause == "refusal":
                    refusals.write_refusal(refusals.AccountRefusal("claude", "main@example.invalid",
                        refusals.UnknownWindow(), refusals.NoResetKnown(), watch_tests.NOW))
                elif cause == "login":
                    fixture.expired_login()
                entry = next_moves.add_next_move("units", 1,
                    "claude99" if cause == "missing account" else "claude2",
                                                 fallback_targets=("claude3",))
                preview = refusal_watch.run_auto_moves(watch_tests.NOW, dry_run=True)
                self.assertTrue(any("would move from claude1 to claude3" in line for line in preview))
                self.assertEqual(next_moves.read_next_moves(), (entry,))
                self.assertEqual(fixture.moves.calls, [])
                _ = refusal_watch.run_auto_moves(watch_tests.NOW)
                self.assertEqual([call.target for call in fixture.moves.calls], ["claude3"])
                self.assertEqual(next_moves.read_next_moves(), ())
                self.assertEqual(fixture.notifications, [])

    def test_current_account_target_consumes_the_entry_without_a_move(self) -> None:
        for target, fallbacks in (("claude1", ()), ("claude1", ("claude3",)), ("claude2", ("claude1",))):
            with self.subTest(target=target, fallbacks=fallbacks), self.watch_fixture() as fixture:
                _ = fixture.groups()
                fixture.reading("main@example.invalid", 0)
                entry = next_moves.add_next_move("units", 1, target, fallback_targets=fallbacks)
                self.assertEqual(refusal_watch.run_auto_moves(watch_tests.NOW, dry_run=True), ["units: unchanged"])
                self.assertEqual(next_moves.read_next_moves(), (entry,))
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(refusal_watch.run_auto_moves(watch_tests.NOW), [])
                self.assertEqual(output.getvalue().splitlines(), [f"Removed next move units 1 at 1% to {target}."])
                self.assertEqual(next_moves.read_next_moves(), ())
                self.assertEqual(fixture.moves.calls, [])
                self.assertEqual(fixture.notifications, [])

    def test_current_account_fallback_stays_queued_after_the_selection_changes(self) -> None:
        with self.watch_fixture() as fixture:
            _ = fixture.groups()
            fixture.reading("main@example.invalid", 0)
            entry = next_moves.add_next_move("units", 1, "claude2", fallback_targets=("claude1",))
            choose = refusal_watch._choose_auto_move_target  # pyright: ignore[reportPrivateUsage]

            def change_after_choice(rule: refusal_watch.AutoMoveRule, account: str, now: datetime,
                                    account_config: conf.ConfigRead) -> refusal_watch.AutoMoveRule | refusal_watch.BlockedAutoMoveTargets:
                chosen = choose(rule, account, now, account_config)
                assert isinstance(chosen, refusal_watch.AutoMoveRule)
                self.assertEqual(chosen.to, "claude1")
                _ = accounts.set_group_account("units", "claude3", why="operator selection", now=now)
                return chosen

            with patch.object(refusal_watch, "_choose_auto_move_target", side_effect=change_after_choice):
                self.assertEqual(refusal_watch.run_auto_moves(watch_tests.NOW), [])
            self.assertEqual(next_moves.read_next_moves(), (entry,))
            self.assertEqual(fixture.moves.calls, [])

    def test_due_entry_cannot_replace_a_selection_changed_during_the_quota_check(self) -> None:
        for selected in ("claude3", "claude1"):
            with self.subTest(selected=selected), self.watch_fixture() as fixture:
                _ = fixture.groups()
                _ = fixture.owner("unit", host="unit")
                _ = accounts.set_group_account("units", "claude1", why="initial selection", now=watch_tests.NOW)
                fixture.reading(watch_tests.SOURCE_LOGIN, 1)
                fixture.reading(watch_tests.TARGET_LOGIN, 80)
                entry = next_moves.add_next_move("units", 1, "claude3" if selected == "claude1" else "claude2")
                choose = refusal_watch._choose_auto_move_target  # pyright: ignore[reportPrivateUsage]
                hand_state: list[dict[str, bytes]] = []

                def change_after_choice(rule: refusal_watch.AutoMoveRule, account: str, now: datetime,
                                        config: conf.ConfigRead) -> refusal_watch.AutoMoveRule:
                    chosen = choose(rule, account, now, config)
                    assert isinstance(chosen, refusal_watch.AutoMoveRule)
                    self.assertEqual(chosen.to, entry.to)
                    _ = accounts.set_group_account("units", "claude3", why="operator move", now=now)
                    if selected == "claude1":
                        _ = accounts.set_group_account("units", selected, why="operator return", now=now)
                    hand_state.append(fixture.snapshot())
                    return chosen

                with patch.object(refusal_watch, "_choose_auto_move_target", side_effect=change_after_choice):
                    self.assertEqual(refusal_watch.run_auto_moves(watch_tests.NOW), [])
                self.assertEqual(accounts.group_label(accounts.group_accounts(), "units"), selected)
                self.assertEqual(next_moves.read_next_moves(), (entry,))
                self.assertEqual([fixture.snapshot()], hand_state)
                self.assertEqual(fixture.moves.calls, [])
                self.assertEqual(fixture.notifications, [])

    def test_due_entry_stays_queued_when_both_targets_are_blocked(self) -> None:
        with self.watch_fixture() as fixture:
            _ = fixture.groups()
            fixture.reading("main@example.invalid", 0)
            fixture.reading(watch_tests.TARGET_LOGIN, 0)
            entry = next_moves.add_next_move("units", 1, "claude2", fallback_targets=("claude3",))
            for _ in range(2):
                lines = refusal_watch.run_auto_moves(watch_tests.NOW)
                self.assertEqual(len(lines), 1)
                self.assertIn("claude2", lines[0])
                self.assertIn("claude3", lines[0])
            self.assertEqual(len(fixture.notifications), 1)
            fixture.reading(watch_tests.TARGET_LOGIN, 80, at=watch_tests.NOW - timedelta(minutes=11))
            _ = refusal_watch.run_auto_moves(watch_tests.NOW)
            self.assertEqual(len(fixture.notifications), 2)
            self.assertEqual(next_moves.read_next_moves(), (entry,))
            self.assertEqual(fixture.moves.calls, [])

    def test_fallback_hold_uses_the_selected_account_and_keeps_its_clock(self) -> None:
        with self.watch_fixture() as fixture:
            pace_minutes = 30
            self.update_accounts_settings(f"half_point_pace_minutes={pace_minutes}\n")
            hold_minutes = math.ceil(pace_minutes / 2)
            _ = fixture.groups()
            fixture.reading("main@example.invalid", 0)
            fixture.reading(watch_tests.TARGET_LOGIN, 80)
            entry = next_moves.add_next_move("units", 1, "claude2", next_moves.HalfPointHold(),
                                             fallback_targets=("claude3",))
            with (patch.object(next_moves, "account_pace", return_value=next_moves.PaceEstimate(2)) as pace,
                  patch.object(next_moves, "render_time", return_value=watch_tests.NOW)):
                self.assertIn(f"else claude3, hold half a point (≈{hold_minutes} min)", next_moves.list_next_moves())
                pace.assert_called_once_with("claude1", watch_tests.NOW, account_config=ANY)
                pace.reset_mock()
                _ = refusal_watch.run_auto_moves(watch_tests.NOW)
                pace.assert_called_once_with("claude1", watch_tests.NOW, account_config=ANY)
                _ = refusal_watch.run_auto_moves(watch_tests.NOW + timedelta(minutes=1))
                self.assertEqual(pace.call_count, 1)
            self.assertEqual(next_moves.read_next_moves(), (entry,))
            later = watch_tests.NOW + timedelta(minutes=hold_minutes)
            fixture.reading(watch_tests.SOURCE_LOGIN, 0, at=later)
            fixture.reading("main@example.invalid", 0, at=later)
            fixture.reading(watch_tests.TARGET_LOGIN, 80, at=later)
            _ = refusal_watch.run_auto_moves(later)
            self.assertEqual(next_moves.read_next_moves(), ())
            self.assertEqual(accounts.group_label(accounts.group_accounts(), "units"), "claude3")

    def test_replay_repairs_a_fallback_selection_before_consuming_the_entry(self) -> None:
        with self.watch_fixture() as fixture:
            _ = fixture.groups()
            entry = next_moves.add_next_move("units", 1, "claude2", fallback_targets=("claude3",))
            _ = accounts.set_group_account("units", "claude3", why="auto: " + entry.id,
                                           now=watch_tests.NOW, origin=accounts.AutoOrigin())
            accounts.roles_history_file().unlink()
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(refusal_watch.run_auto_moves(watch_tests.NOW), [])
            self.assertEqual(output.getvalue().splitlines(), ["Removed next move units 1 at 1% to claude2."])
            self.assertEqual(next_moves.read_next_moves(), ())
            self.assertIn("auto: " + entry.id, accounts.roles_history_file().read_text())
            self.assertEqual(fixture.moves.calls, [])

    def test_replay_does_not_consume_a_saved_rule_after_an_interrupted_removal(self) -> None:
        with self.watch_fixture() as fixture:
            _ = fixture.groups()
            fixture.reading(watch_tests.SOURCE_LOGIN, 1)
            fixture.reading("main@example.invalid", 80)
            fixture.reading(watch_tests.TARGET_LOGIN, 80)
            earlier = next_moves.add_next_move("showrunners", 1, "claude4")
            entry = next_moves.add_next_move("units", 1, "claude2", next_moves.FixedHold(0), fallback_targets=("claude3",))
            later = next_moves.add_next_move("units", 1, "claude4")
            with (patch.object(next_moves, "write_next_moves", side_effect=OSError("fixture removal failed")),
                  self.assertRaisesRegex(OSError, "fixture removal failed")):
                _ = refusal_watch.run_auto_moves(watch_tests.NOW)
            self.assertEqual(next_moves.read_next_moves(), (earlier, entry, later))
            self.assertEqual(accounts.group_label(accounts.group_accounts(), "units"), "claude2")
            self.assertIn("auto: " + entry.id, accounts.roles_history_file().read_text())

            saved = next_moves.set_first_next_move("units", 2, "claude4")
            self.assertEqual(saved, replace(entry, id=saved.id, at_percent=2, to="claude4"))
            self.assertEqual(next_moves.read_next_moves(), (earlier, saved, later))
            self.assertEqual(refusal_watch.run_auto_moves(watch_tests.NOW), [])
            self.assertEqual(next_moves.read_next_moves(), (earlier, saved, later))
            self.assertNotEqual(saved.id, entry.id)
            self.assertEqual(accounts.group_label(accounts.group_accounts(), "units"), "claude2")
            self.assertEqual(fixture.moves.calls, [])

    def test_add_and_remove_keep_entry_order_and_preserve_the_other_groups_plan(self) -> None:
        self.assertEqual(next_moves.read_next_moves(), ())
        self.assertFalse(next_moves.next_moves_file().exists())
        first = next_moves.add_next_move("units", 1, "claude4", 5)
        second = next_moves.add_next_move("units", 1, "claude2", 5)
        runner = next_moves.add_next_move("showrunners", 2, "claude2")
        self.assertEqual(next_moves.read_next_moves(), (first, second, runner))
        self.assertNotEqual(first.id, second.id)
        next_moves.remove_next_move("units", next_moves.GroupPosition(2))
        self.assertEqual(next_moves.read_next_moves(), (first, runner))
        before = next_moves.next_moves_file().read_bytes()
        with self.assertRaises(next_moves.NextMoveError):
            next_moves.remove_next_move("units", next_moves.GroupPosition(2))
        self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
        next_moves.remove_next_move("units", next_moves.GroupPosition(1))
        next_moves.remove_next_move("showrunners", next_moves.GroupPosition(1))
        self.assertEqual(next_moves.read_next_moves(), ())

    def test_set_first_replaces_only_the_groups_first_entry_or_appends_one(self) -> None:
        runner = next_moves.add_next_move("showrunners", 2, "claude2")
        added = next_moves.set_first_next_move("units", 1, "claude3")
        self.assertEqual(next_moves.read_next_moves(), (runner, added))
        self.assertEqual((added.group, added.at_percent, next_moves.target_label(added)), ("units", 1, "claude3"))
        later = next_moves.add_next_move("units", 5, "claude4", next_moves.HalfPointHold())
        replaced = next_moves.set_first_next_move("units", 1, "claude2")
        self.assertNotEqual(replaced.id, added.id)
        self.assertEqual(next_moves.read_next_moves(), (runner, replaced, later))
        self.assertIsInstance(replaced, next_moves.ClaudeGroupMove)
        self.assertEqual(cast(next_moves.ClaudeGroupMove, replaced).hold_mode, next_moves.FixedHold(0))
        self.assertEqual(next_moves.set_first_next_move("units", 1, "claude2"), replaced)
        changed_percent = next_moves.set_first_next_move("units", 1.5, "claude2")
        self.assertNotEqual(changed_percent.id, replaced.id)
        self.assertEqual(changed_percent, replace(replaced, id=changed_percent.id, at_percent=1.5))
        with self.assertRaises(next_moves.NextMoveError):
            _ = next_moves.set_first_next_move("units", 1, "codex2")
        self.assertEqual(next_moves.read_next_moves(), (runner, changed_percent, later))

    def test_reset_entry_replaces_the_first_entry_round_trips_and_lists_its_time(self) -> None:
        reset = next_moves.TargetReset(NOW + timedelta(hours=5))
        _ = next_moves.add_next_move("units", 5, "claude4", next_moves.HalfPointHold(), fallback_targets=("claude2",))
        entry = next_moves.set_first_next_move("units", 0, "claude3", at_reset=reset)
        assert isinstance(entry, next_moves.ClaudeGroupMove)
        self.assertEqual((entry.at_reset, entry.hold_mode, entry.fallback_targets, entry.measure),
                         (reset, next_moves.FixedHold(0), (), next_moves.QuotaMeasure.ALL_MODELS))
        self.assertEqual(next_moves.read_next_moves(), (entry,))
        self.assertIn('"at_reset": "2026-10-17T05:00:00+00:00"', next_moves.encode_next_moves((entry,)))
        self.assertEqual(next_moves.set_first_next_move("units", 0, "claude3", at_reset=reset), entry)
        with patch.dict(os.environ, {"USER_ZONE": "UTC"}):
            self.assertEqual(next_moves.format_next_move_trigger(entry), "claude3 reset Sat 10-17 05:00 UTC")
        percent = next_moves.set_first_next_move("units", 1, "claude3")
        assert isinstance(percent, next_moves.ClaudeGroupMove)
        self.assertEqual(percent.at_reset, next_moves.NO_TARGET_RESET)
        self.assertNotIn('"at_reset"', next_moves.encode_next_moves((percent,)))
        with self.assertRaisesRegex(next_moves.NextMoveError, "reset entry takes no percent"):
            _ = next_moves.ClaudeGroupMove("bad", "units", 1, 0, "claude2", NOW, at_reset=reset)
        with self.assertRaises(next_moves.NextMoveError):
            _ = next_moves.TargetReset(datetime(2026, 10, 17))
        workers = {"id": "w", "group": "workers", "at_percent": 0, "to": "codex2", "added_at": NOW.isoformat(),
                   "at_reset": reset.at.isoformat()}
        with self.assertRaisesRegex(next_moves.NextMoveError, "workers entries cannot move at a reset"):
            _ = next_moves.decode_next_moves(json.dumps([workers]))

    def test_remote_set_first_keeps_the_hosts_hold_and_fallback_in_one_write(self) -> None:
        original = next_moves.add_next_move("units", 1, "claude2", next_moves.HalfPointHold(),
                                            fallback_targets=("claude4", "claude5"))
        assert isinstance(original, next_moves.ClaudeGroupMove)

        def remote(arguments: tuple[str, ...]) -> str:
            self.assertEqual((arguments[0], *arguments[2:]), ("next-write", "--replace-first"))
            with (patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(accounts, "claude_account_dir", return_value=self.home / "claude2"),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(accounts.main(list(arguments)), 0)
            return output.getvalue()

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote) as write):
            entry = next_moves.set_first_next_move("units", 1, "claude2", measure=next_moves.QuotaMeasure.FABLE)
        write.assert_called_once()
        self.assertNotEqual(entry.id, original.id)
        self.assertEqual(entry, replace(original, id=entry.id, measure=next_moves.QuotaMeasure.FABLE))
        self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_group_positions_are_one_based_and_out_of_range_edits_preserve_the_log(self) -> None:
        for value in (0, -1, True):
            with self.subTest(value=value), self.assertRaises(next_moves.NextMoveError):
                _ = next_moves.GroupPosition(value)
        entry = next_moves.add_next_move("units", 1, "claude2")
        before = next_moves.next_moves_file().read_bytes()
        with self.assertRaises(next_moves.GroupPositionOutOfRange) as error:
            next_moves.move_next_move("units", next_moves.GroupPosition(1), next_moves.GroupPosition(2))
        self.assertEqual((error.exception.group, error.exception.requested, error.exception.size),
                         ("units", next_moves.GroupPosition(2), 1))
        with self.assertRaises(next_moves.GroupPositionOutOfRange) as error:
            _ = next_moves.add_next_move("units", 1, "claude3",
                insertion=next_moves.InsertAt(next_moves.GroupPosition(3)))
        self.assertEqual((error.exception.group, error.exception.requested, error.exception.size),
                         ("units", next_moves.GroupPosition(3), 1))
        self.assertEqual(next_moves.read_next_moves(), (entry,))
        self.assertEqual(next_moves.next_moves_file().read_bytes(), before)

    def test_positional_edits_preserve_surviving_ids_and_the_other_groups_interleaved_order(self) -> None:
        entries: tuple[next_moves.NextMove, ...] = (
            next_moves.ClaudeGroupMove("unit-one", "units", 1, 5, "claude2", NOW),
            next_moves.WorkersMove("worker-one", 1, next_moves.WorkersToClaude(), NOW),
            next_moves.ClaudeGroupMove("runner-one", "showrunners", 1, 0, "claude3", NOW),
            next_moves.ClaudeGroupMove("unit-two", "units", 2, 5, "claude3", NOW),
            next_moves.ClaudeGroupMove("runner-two", "showrunners", 2, 0, "claude2", NOW),
            next_moves.WorkersMove("worker-two", 2, next_moves.CodexWorkersTarget("codex2"), NOW))
        groups: tuple[next_moves.NextMoveGroup, ...] = ("showrunners", "units", "workers")
        for group in groups:
            with self.subTest(group=group):
                with next_moves.next_moves_lock():
                    next_moves.write_next_moves(entries)
                own = [entry for entry in entries if entry.group == group]
                others = [entry for entry in entries if entry.group != group]
                next_moves.move_next_move(group, next_moves.GroupPosition(2), next_moves.GroupPosition(1))
                changed = next_moves.read_next_moves()
                self.assertEqual([entry for entry in changed if entry.group == group], list(reversed(own)))
                self.assertEqual([entry for entry in changed if entry.group != group], others)
                self.assertEqual({entry.id for entry in changed}, {entry.id for entry in entries})
                inserted = next_moves.add_next_move(group, 3, "claude" if group == "workers" else "claude4",
                    insertion=next_moves.InsertAt(next_moves.GroupPosition(2)))
                changed = next_moves.read_next_moves()
                self.assertEqual([entry for entry in changed if entry.group == group], [own[1], inserted, own[0]])
                self.assertEqual([entry for entry in changed if entry.group != group], others)
                next_moves.remove_next_move(group, next_moves.GroupPosition(3))
                changed = next_moves.read_next_moves()
                self.assertEqual([entry for entry in changed if entry.group == group], [own[1], inserted])
                self.assertEqual([entry for entry in changed if entry.group != group], others)
                self.assertEqual({entry.id for entry in changed},
                                 ({entry.id for entry in entries} - {own[0].id}) | {inserted.id})
                appended = next_moves.add_next_move(group, 4, "claude" if group == "workers" else "claude4",
                    insertion=next_moves.AppendToGroup())
                self.assertEqual([entry for entry in next_moves.read_next_moves() if entry.group == group],
                                 [own[1], inserted, appended])

    def test_remote_position_verbs_forward_group_and_positions_without_reading_the_queue(self) -> None:
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", return_value="") as remote):
            next_moves.move_next_move("showrunners", next_moves.GroupPosition(2), next_moves.GroupPosition(1))
            remote.assert_called_once_with(("next", "move", "showrunners", "2", "1"))
            remote.reset_mock()
            next_moves.remove_next_move("workers", next_moves.GroupPosition(3))
            remote.assert_called_once_with(("next", "remove", "workers", "3"))
        self.assertFalse(next_moves.next_moves_file().exists())

    def test_remote_insert_sends_a_position_resolved_by_the_host_instead_of_a_replacement_log(self) -> None:
        def remote(arguments: tuple[str, ...]) -> str:
            self.assertEqual(arguments[0], "next-write")
            self.assertEqual(arguments[2:], ("--at", "2"))
            entry, = next_moves.decode_next_moves(arguments[1])
            self.assertEqual((entry.group, next_moves.target_label(entry)), ("workers", "claude"))
            return next_moves.encode_next_moves((entry,))

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote) as transport):
            _ = next_moves.add_next_move("workers", 1, "claude",
                insertion=next_moves.InsertAt(next_moves.GroupPosition(2)))
        transport.assert_called_once()
        self.assertFalse(next_moves.next_moves_file().exists())

    def test_remote_read_uses_host_log_without_creating_a_local_copy(self) -> None:
        document = json.dumps([{"id": "remote-entry", "group": "units", "at_percent": 1,
            "hold_minutes": 5, "to": "claude2", "added_at": NOW.isoformat()}])
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", return_value=document) as remote):
            entries = next_moves.read_next_moves()
        self.assertEqual(entries, (next_moves.ClaudeGroupMove("remote-entry", "units", 1, 5, "claude2", NOW),))
        remote.assert_called_once_with(("next-read",))
        self.assertFalse(next_moves.next_moves_file().exists())

    def test_workers_entries_round_trip_alongside_claude_entries_and_remove_independently(self) -> None:
        unit = next_moves.add_next_move("units", 1, "claude4", 5)
        codex = next_moves.add_next_move("workers", 1, "codex2")
        claude = next_moves.add_next_move("workers", 0, "claude")
        self.assertIsInstance(codex, next_moves.WorkersMove)
        self.assertIsInstance(claude, next_moves.WorkersMove)
        assert isinstance(codex, next_moves.WorkersMove)
        assert isinstance(claude, next_moves.WorkersMove)
        self.assertEqual(codex.to, next_moves.CodexWorkersTarget("codex2"))
        self.assertEqual(claude.to, next_moves.WorkersToClaude())
        entries = next_moves.read_next_moves()
        self.assertEqual(entries, (unit, codex, claude))
        self.assertIn("workers 1: at 1% → codex2", next_moves.render_next_move(codex))
        self.assertIn("workers 1: at 0% → claude", next_moves.render_next_move(claude))
        stored = cast(list[dict[str, object]], json.loads(next_moves.encode_next_moves(entries)))
        self.assertEqual([row["to"] for row in stored], ["claude4", "codex2", "claude"])
        self.assertNotIn("hold_minutes", stored[1])
        next_moves.remove_next_move("workers", next_moves.GroupPosition(1))
        self.assertEqual(next_moves.read_next_moves(), (unit, claude))

    def test_numbered_claude_workers_target_survives_storage_and_listing(self) -> None:
        entry = next_moves.add_next_move("workers", 1, "claude4")
        self.assertEqual(next_moves.read_next_moves(), (entry,))
        assert isinstance(entry, next_moves.WorkersMove)
        self.assertEqual(entry.to, next_moves.WorkersToClaude(next_moves.ClaudeWorkersTarget("claude4")))
        self.assertIn("workers 1: at 1% → claude4", next_moves.list_next_moves())

    def test_workers_hold_and_wrong_tool_targets_are_refused_without_changing_the_log(self) -> None:
        entry = next_moves.add_next_move("units", 1, "claude4")
        for target, hold in (("codex2", 5), ("claude", 1), ("claude0", 0), ("codex0", 0)):
            with self.subTest(target=target, hold=hold):
                with self.assertRaises(next_moves.NextMoveError):
                    _ = next_moves.add_next_move("workers", 1, target, hold)
                self.assertEqual(next_moves.read_next_moves(), (entry,))
        document = [{"id": "workers-held", "group": "workers", "at_percent": 1,
                     "hold_minutes": 1, "to": "claude", "added_at": NOW.isoformat()}]
        with self.assertRaises(next_moves.NextMoveError):
            _ = next_moves.decode_next_moves(json.dumps(document))

    def test_remote_workers_add_and_read_preserve_target_variants_without_local_log(self) -> None:
        for target in ("codex2", "claude", "claude4"):
            with self.subTest(target=target):
                def remote(arguments: tuple[str, ...]) -> str:
                    self.assertEqual(arguments[0], "next-write")
                    received = next_moves.decode_next_moves(arguments[1])
                    self.assertIsInstance(received[0], next_moves.WorkersMove)
                    self.assertEqual(next_moves.target_label(received[0]), target)
                    return arguments[1]

                with (patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "ssh_role_map", side_effect=remote)):
                    entry = next_moves.add_next_move("workers", 1, target)
                self.assertIsInstance(entry, next_moves.WorkersMove)
                self.assertFalse(next_moves.next_moves_file().exists())

    def test_remote_failure_refuses_instead_of_reading_a_different_local_plan(self) -> None:
        local = next_moves.add_next_move("units", 1, "claude2")
        before = next_moves.next_moves_file().read_bytes()
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=role_map.RoleMapUnavailable("host unavailable"))):
            with self.assertRaises((next_moves.NextMoveError, role_map.RoleMapUnavailable)):
                _ = next_moves.read_next_moves()
        self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
        self.assertEqual(next_moves.read_next_moves(), (local,))

    def test_invalid_log_is_refused_without_rewriting_it(self) -> None:
        entry = {"id": "entry", "group": "units", "at_percent": 1, "hold_minutes": 10,
                 "to": "claude2", "added_at": NOW.isoformat()}
        cases: tuple[object, ...] = (
            {}, [{**entry, "group": "workers"}], [{**entry, "at_percent": True}],
            [{**entry, "at_percent": 101}], [{**entry, "hold_minutes": -1}],
            [{**entry, "hold_minutes": 10 ** 400}], [{**entry, "added_at": "2026-10-17T00:00:00"}],
            [entry, entry],
        )
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True)
        for value in cases:
            with self.subTest(value=value):
                original = json.dumps(value)
                _ = path.write_text(original)
                with self.assertRaises(next_moves.NextMoveError):
                    _ = next_moves.read_next_moves()
                self.assertEqual(path.read_text(), original)

    def test_started_rows_show_stored_minutes_source_and_rounded_time_remaining(self) -> None:
        half = next_moves.ClaudeGroupMove("half", "units", 1.234567, next_moves.HalfPointHold(), "claude4", NOW)
        fixed = next_moves.ClaudeGroupMove("fixed", "units", 1, 30, "claude4", NOW)
        cases = (
            (half, next_moves.ResolvedHold(34, next_moves.PaceEstimate(0.901)),
             "units 1: at 1.234567% → claude4, hold half a point (34 min at 0.9 points/hour, 12 min left)"),
            (half, next_moves.ResolvedHold(40, next_moves.NoUsablePace()),
             "units 1: at 1.234567% → claude4, hold half a point (40 min default: no pace history, 18 min left)"),
            (fixed, next_moves.ResolvedHold(30, next_moves.FixedHold(30)),
             "units 1: at 1% → claude4, hold 30 min (8 min left)"))
        for entry, duration, expected in cases:
            with (self.subTest(source=duration.source),
                  patch.object(next_moves, "render_time", return_value=NOW + timedelta(minutes=22, seconds=1)) as clock,
                  patch.object(accounts, "group_half_point_hold", side_effect=AssertionError("started hold read fresh pace"))):
                self.assertEqual(next_moves.render_next_move(entry,
                    started_hold=next_moves.StartedHold(NOW, duration)), expected)
                clock.assert_called_once_with()

    def test_started_hold_at_or_past_its_deadline_reads_hold_over(self) -> None:
        entry = next_moves.ClaudeGroupMove("half", "units", 1, next_moves.HalfPointHold(), "claude4", NOW)
        held = next_moves.StartedHold(NOW, next_moves.ResolvedHold(30, next_moves.PaceEstimate(1)))
        for elapsed, remaining in ((timedelta(minutes=29, seconds=59), "1 min left"),
                                   (timedelta(minutes=30), "hold over"),
                                   (timedelta(minutes=31), "hold over")):
            with self.subTest(elapsed=elapsed), patch.object(next_moves, "render_time", return_value=NOW + elapsed):
                self.assertEqual(next_moves.render_next_move(entry, started_hold=held),
                    f"units 1: at 1% → claude4, hold half a point (30 min at 1 points/hour, {remaining})")

    def test_unstarted_rows_keep_the_current_estimate_and_fixed_hold_forms(self) -> None:
        half = next_moves.ClaudeGroupMove("half", "units", 1, next_moves.HalfPointHold(), "claude4", NOW)
        for duration, expected in ((next_moves.ResolvedHold(30, next_moves.PaceEstimate(1)), "≈30 min"),
                                   (next_moves.ResolvedHold(40, next_moves.NoUsablePace()),
                                    "40 min default: no pace history")):
            with (self.subTest(source=duration.source), patch.object(next_moves, "render_time", return_value=NOW),
                  patch.object(accounts, "group_half_point_hold", return_value=duration) as estimate):
                self.assertEqual(next_moves.render_next_move(half, started_hold=next_moves.HoldNotStarted()),
                                 f"units 1: at 1% → claude4, hold half a point ({expected})")
                estimate.assert_called_once_with("units", NOW)
        fixed = next_moves.ClaudeGroupMove("fixed", "units", 1, 30, "claude4", NOW)
        self.assertEqual(next_moves.render_next_move(fixed, started_hold=next_moves.HoldNotStarted()),
                         "units 1: at 1% → claude4, hold 30 min")

    def test_listed_percent_round_trips_for_claude_and_workers_entries(self) -> None:
        for percent, displayed in ((1.234567, "1.234567"), (1, "1"), (0, "0"), (100, "100"),
                                   (1.0000000000000002, "1.0000000000000002"),
                                   (99.99999999999999, "99.99999999999999"), (5e-324, "5e-324")):
            entries: tuple[next_moves.NextMove, ...] = (
                next_moves.ClaudeGroupMove("unit", "units", percent, 5, "claude2", NOW),
                next_moves.ClaudeGroupMove("runner", "showrunners", percent, 5, "claude3", NOW),
                next_moves.WorkersMove("worker", percent, next_moves.WorkersToClaude(), NOW))
            with self.subTest(percent=percent):
                for line in next_moves.render_next_moves(entries).splitlines():
                    if line:
                        token = line.split("at ", 1)[1].split("%", 1)[0]
                        self.assertEqual(token, displayed)
                        self.assertEqual(float(token), percent)

    def test_half_point_and_legacy_fixed_entries_round_trip_without_losing_the_mode(self) -> None:
        half = next_moves.ClaudeGroupMove("half", "units", 1, next_moves.HalfPointHold(), "claude2", NOW)
        fixed = next_moves.ClaudeGroupMove("fixed", "showrunners", 1, next_moves.FixedHold(17), "claude3", NOW)
        encoded = next_moves.encode_next_moves((half, fixed))
        self.assertEqual(next_moves.decode_next_moves(encoded), (half, fixed))
        legacy = json.dumps([{"id": "legacy", "group": "units", "at_percent": 1,
                              "hold_minutes": 9, "to": "claude2", "added_at": NOW.isoformat()}])
        entry, = next_moves.decode_next_moves(legacy)
        assert isinstance(entry, next_moves.ClaudeGroupMove)
        self.assertEqual(entry.hold_mode, next_moves.FixedHold(9))
        for group, mode in (("units", "unknown-future-mode"), ("workers", "half-point")):
            document = json.dumps([{"id": "invalid", "group": group, "at_percent": 1,
                "hold_mode": mode, "to": "claude" if group == "workers" else "claude2",
                "added_at": NOW.isoformat()}])
            with self.subTest(group=group, mode=mode), self.assertRaises(next_moves.NextMoveError):
                _ = next_moves.decode_next_moves(document)

    def test_half_point_duration_keeps_the_callers_settings_after_a_live_change(self) -> None:
        default = 48
        self.update_accounts_settings(f"hold_default_minutes={default}\n")
        account_config = conf.read("accounts")
        self.update_accounts_settings("hold_default_minutes=99\n")
        with (patch.object(next_moves, "account_pace", return_value=next_moves.NoUsablePace()),
              patch.object(conf, "read", side_effect=AssertionError("hold read the configuration again"))):
            resolved = next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW,
                                                account_config=account_config)
        self.assertEqual(resolved, next_moves.ResolvedHold(default, next_moves.NoUsablePace()))

    def test_half_point_hold_reads_current_settings_for_the_named_request(self) -> None:
        default = 48
        self.update_accounts_settings(f"hold_default_minutes={default}\n")
        with (patch.object(conf, "read", wraps=conf.read) as reads,
              patch.object(next_moves, "account_pace", return_value=next_moves.NoUsablePace())):
            resolved = next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW,
                                                account_config=UseConfiguredValue.CURRENT)
        self.assertEqual(resolved, next_moves.ResolvedHold(default, next_moves.NoUsablePace()))
        reads.assert_called_once_with("accounts")

    def save_weekly_pace_reading(self, left: float, reset: datetime) -> accounts.AccountStatus:
        login = "fixture-pace@example.invalid"
        usage = usage_store.StoredUsage(weekly=usage_store.StoredWindow(
            left=left, at=NOW.isoformat(), resets=reset.isoformat()))
        usage_store.write({usage_store.key("Claude", login): usage})
        return accounts.AccountStatus("~/.claude1", self.home / ".claude1", True, True, True,
                                      "claude1", login, "", (), (), accounts.McpServerDifferences())

    def save_pace_history(self, samples: list[tuple[str, int, float]]) -> None:
        _ = run_out.READINGS_LOG.write_text("\n".join(json.dumps({"account": label,
            "at": (NOW - timedelta(minutes=age)).isoformat(), "remaining": left})
            for label, age, left in samples), encoding="utf-8")

    def test_half_point_duration_uses_selected_accounts_recent_rate(self) -> None:
        lookback = 45
        pace_minutes = 41
        config = conf.path("accounts")
        self.update_accounts_settings(f"rate.lookback_minutes={lookback}\nhalf_point_pace_minutes={pace_minutes}\n")
        account_config = conf.read(config)
        ages = range(lookback, -1, -15)
        for recent in (1.0, 0.7):
            with self.subTest(recent=recent):
                samples = [("claude1", age, 51 - recent * (lookback - age) / 60) for age in ages]
                samples += [("claude2", age, 80 - (lookback - age) / 3) for age in ages]
                samples.append(("claude1", lookback + 15, 91))
                self.save_pace_history(samples)
                status = self.save_weekly_pace_reading(51 - recent * lookback / 60, NOW + timedelta(days=1))
                with patch.object(accounts, "account_statuses", return_value=[status]):
                    resolved = next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW,
                                                       account_config=account_config)
                self.assertEqual(resolved.minutes, math.ceil(pace_minutes / recent))
                assert isinstance(resolved.source, next_moves.PaceEstimate)
                self.assertAlmostEqual(resolved.source.points_per_hour, recent)

    def test_unusable_pace_uses_the_named_default_and_fixed_holds_do_not_read_history(self) -> None:
        """Nate: "you should use the last hour just as we do on the accounts page - it's obvious"."""
        default = 48
        lookback = 60
        self.update_accounts_settings(f"hold_default_minutes={default}\nrate.lookback_minutes={lookback}\n")
        status = self.save_weekly_pace_reading(60, NOW + timedelta(days=1))
        with patch.object(accounts, "account_statuses", return_value=[status]):
            self.assertEqual(next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW),
                             next_moves.ResolvedHold(default, next_moves.NoUsablePace()))
            self.save_pace_history([("claude1", 5, 61), ("claude1", 0, 60)])
            self.assertEqual(next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW),
                             next_moves.ResolvedHold(default, next_moves.NoUsablePace()))
        with patch.object(run_out, "read_account_history", side_effect=AssertionError("fixed hold read pace")):
            self.assertEqual(next_moves.resolve_hold(next_moves.FixedHold(7.5), "claude1", NOW),
                             next_moves.ResolvedHold(7.5, next_moves.FixedHold(7.5)))

    def test_half_point_hold_uses_the_page_rate_across_a_weekly_reset(self) -> None:
        lookback, pace_minutes, default = 60, 42, 48
        self.update_accounts_settings(f"rate.lookback_minutes={lookback}\n"
                                 + f"half_point_pace_minutes={pace_minutes}\nhold_default_minutes={default}\n")
        settings = conf.read("accounts")
        reset = NOW + timedelta(weeks=1, minutes=-6)
        status = self.save_weekly_pace_reading(60, reset)
        row = accounts.StatusRow("claude1", "claude", status.folder, status.login, (), 60, reset,
                                 accounts.StatusUnavailable(), "", False, NOW, agent_accounts.UsageReadOutcome.OK,
                                 accounts.StatusUnavailable(), stored_weekly_reset=reset)
        self.save_pace_history([("claude1", age, left) for age, left in
                                ((60, 27), (45, 25), (30, 23), (15, 21), (7, 19), (5, 61), (0, 60))])
        with patch.object(accounts, "account_statuses", return_value=[status]):
            inputs = accounts.read_account_usage_rate_inputs((row,), NOW, account_config=settings, role_arrivals=())
            rate = accounts.account_usage_rate("claude1", NOW, account_config=settings, inputs=inputs)
            hold = next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW, account_config=settings)
        assert isinstance(rate, run_out.WholeWindowRate)
        self.assertEqual(rate.usage, run_out.ObservedUsage(9, timedelta(minutes=58), NOW - timedelta(hours=1), NOW))
        self.assertEqual(hold, next_moves.ResolvedHold(math.ceil(pace_minutes / rate.points_per_hour),
                                                      next_moves.PaceEstimate(rate.points_per_hour)))

    def test_half_point_hold_uses_the_default_for_zero_usage_across_a_reset(self) -> None:
        lookback, default = 60, 48
        self.update_accounts_settings(f"rate.lookback_minutes={lookback}\nhold_default_minutes={default}\n")
        settings = conf.read("accounts")
        reset = NOW + timedelta(weeks=1, minutes=-6)
        status = self.save_weekly_pace_reading(60, reset)
        row = accounts.StatusRow("claude1", "claude", status.folder, status.login, (), 60, reset,
                                 accounts.StatusUnavailable(), "", False, NOW, agent_accounts.UsageReadOutcome.OK,
                                 accounts.StatusUnavailable(), stored_weekly_reset=reset)
        self.save_pace_history([("claude1", age, 40.0) for age in (60, 45, 30, 15, 7)]
                               + [("claude1", 5, 60.0), ("claude1", 0, 60.0)])
        with patch.object(accounts, "account_statuses", return_value=[status]):
            inputs = accounts.read_account_usage_rate_inputs((row,), NOW, account_config=settings, role_arrivals=())
            rate = accounts.account_usage_rate("claude1", NOW, account_config=settings, inputs=inputs)
            hold = next_moves.resolve_hold(next_moves.HalfPointHold(), "claude1", NOW, account_config=settings)
        self.assertEqual(rate, run_out.NoUsageRate())
        self.assertEqual(hold, next_moves.ResolvedHold(default, next_moves.NoUsablePace()))


class WorkersNextMoveTests(unittest.TestCase):
    def test_workers_move_to_a_chosen_claude_account_at_the_saved_percent(self) -> None:
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = self.enterContext(patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected ssh")))
        fixture = set_up_fixture(self.addCleanup, quota_alert_test_support.CodexZeroEpisodeFixture())
        _ = (fixture.root / ".claude.json").write_text("{}", encoding="utf-8")
        create_claude_account("claude2", "fixture-claude@example.invalid")
        entry = next_moves.set_first_next_move("workers", 1, "claude2")

        with patch.dict(os.environ, {"QUOTA_TEST_ROLE": "", "MODELS_CONFIG_PUBLISH": "0"}):
            _ = quota_alert.run_workers_next_moves(fixture.readings(fixture.now, left=2), fixture.now)
            self.assertEqual(next_moves.read_next_moves(), (entry,))
            self.assertEqual(quota_alert.registry_assignments()["worker"], "codex")
            self.assertEqual(moves.read_moves(), [])

            _ = quota_alert.run_workers_next_moves(fixture.readings(fixture.now, left=1), fixture.now)
            self.assertEqual(next_moves.read_next_moves(), ())
            self.assertEqual(quota_alert.registry_assignments()["worker"], "claude")
            self.assertEqual(role_map.read_role_map().workers_claude,
                             role_map.NamedWorkersClaudeAccount("claude2", quota_alert.OPERATOR_CLAUDE_ROUTE_END))

            _ = quota_alert.run_workers_next_moves(fixture.readings(fixture.now, left=1), fixture.now)

        request, confirmation = moves.read_moves()
        assert request["kind"] == "requested"
        assert confirmation["kind"] == "confirmed"
        self.assertEqual((request["tool"], request["subject"], request["from"], request["to"]),
                         ("claude", "workers", "codex1", "claude2"))
        self.assertEqual((request.get("request_id"), request.get("cause"), request["why"]),
                         (entry.id, "by hand", f"nate: queued workers move {entry.id}"))
        self.assertEqual(confirmation["move_id"], request["move_id"])
        fixture.swap.assert_not_called()

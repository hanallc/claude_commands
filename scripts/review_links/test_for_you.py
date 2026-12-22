"""Test the shared action reader with fixture stores and comparison caches."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
from subprocess import run as run_fixture_git
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import ExitStack, nullcontext, redirect_stderr
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from itertools import product
from pathlib import Path
from threading import Thread
from typing import Literal, cast, override
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from scripts.production.question_test_support import legacy_question_store
from scripts.production import list_records
from scripts.console_text.test_support import accepting_console_text
from scripts.for_you.action import PRICE_READ_REQUESTER, ActionStore, ActionStoreError, WordDecision
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib import atomic_file
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import refused_actions, staff, the_list, update_registration
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.rebuild import need
from scripts.review_links import answer_sources, change_browser, change_page, console, for_you, for_you_page, page_frame, review_items, review_page, staff_names
from scripts.statusline import for_you_count, rebuild_row
from scripts.whoami import github_unlock


def comparison_cache_details(expected: rebuild_row.ExpectedSystems, observed: dict[str, str],
                             probes: rebuild_row.RunningSystemProbes) -> str:
    """Write the comparison fields for a cache fixture."""
    return json.dumps({
        **asdict(expected),
        "running_system_probes": probes.details(),
        "confirmed_running_systems": {
            machine: asdict(rebuild_row.ConfirmedRunningSystem(path, 1.0))
            for machine, path in observed.items()
        },
        "evaluated_system_paths": {
            machine: rebuild_row.EvaluatedSystemPath(expected.path_for(machine), 1.0, expected.commit).details()
            for machine in rebuild_row.MACHINES
        },
    })


class ForYouTests(unittest.TestCase):
    """Read fixtures without contacting a machine or changing a real store."""

    root: Path = Path()
    config: Path = Path()
    cache: Path = Path()
    store: ActionStore = ActionStore(Path())

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "comparison"
        self.config = self.root / "statusline.conf"
        _ = self.config.write_text("\n".join((
            f"rebuild.repo={self.root / 'nixos'}", "rebuild.ref=main", "rebuild.natedev=natedev", "rebuild.mac=MacBook-Pro",
            f"rebuild.cwd.natedev={self.root / 'nixos'}", "rebuild.cwd.mac=/fixture/mac/nixos",
            "rebuild.ssh=mac", "rebuild.interval=60", "rebuild.eval_timeout=120", "rebuild.eval_retry_seconds=600",
            f"rebuild.generations={self.root / 'generations.log'}",
            f"rebuild.cache={self.cache}")), encoding="utf-8")
        self.write_comparison()
        timer = self.root / "notifier/refused-actions/conf"
        timer.parent.mkdir(parents=True)
        _ = timer.write_text("EVERY=1\n", encoding="utf-8")
        _ = timer.with_name("state").write_text("ENABLED=1\n", encoding="utf-8")
        self.store = ActionStore(self.root / "actions")
        self.enterContext(patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.store.folder),
                                               "REBUILD_NEEDS_DIR": str(self.root / "needs"),
                                               "SHOWRUNNER_STATE_DIR": str(self.root / "production"),
                                               "STAFF_FILE": str(self.root / "staff.json"),
                                               "NOTIFY_STATE_DIR": str(self.root / "notify"),
                                               "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
                                               "CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}))
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("staff-a"), "producer", "Alice", staff.StaffRoot(),
                                                    current_session=staff.StaffId("session-a")),))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = self.enterContext(patch("scripts.accounts.account_colors.role_colors", return_value={}))
        _ = self.enterContext(patch("subprocess.run", side_effect=AssertionError("The reader executed a command.")))

    def console_payload(self) -> console.ForYouPayload:
        return console.for_you_payload(delivery_status=change_page.DeliveryStatus(self.root / "reviews"))

    def file_refusal(self, unit: staff.StaffRow, now: datetime) -> update_registration.QuestionRecord:
        draft = update_registration.RefusalQuestion(
            f"{unit.id}/session/reset", "The unit tried to move it.", "mv old new", "The permission check refused the command.",
            "The archive needs the file.", (update_registration.RefusalAnswer("Move it", "The archive gets the file."),
                                            update_registration.RefusalAnswer("Keep it", "The file stays here.")),
            "Move the file?")
        return update_registration.file_refusal_question(unit, now, draft)

    def refusal_members(self) -> tuple[staff.StaffSnapshot, staff.StaffRow]:
        owner = staff.StaffRow(staff.StaffId(fixture_runtime_id("owner")), "showrunner", "release", staff.StaffRoot(),
                               current_session=staff.StaffId(fixture_runtime_id("owner-session")))
        unit = staff.StaffRow(staff.StaffId(fixture_runtime_id("unit")), "unit", "report", staff.ReportsTo(owner.id),
                              current_session=staff.StaffId(fixture_runtime_id("unit-session")),
                              unit_type=staff.UnitDetails("direct"))
        keeper = staff.StaffRow(staff.StaffId(fixture_runtime_id("keeper")), "producer", "keeper", staff.StaffRoot(),
                                current_session=staff.StaffId(fixture_runtime_id("keeper-session")))
        members = staff.StaffSnapshot((owner, unit, keeper))
        _ = write_config_fixture(self.root / "console.conf", f"page.list.owner={keeper.id}\n")
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [member.to_json() for member in members.rows]}))
        return members, unit

    @legacy_question_store()
    def test_refusal_question_supplies_the_link_until_it_closes(self) -> None:
        members, unit = self.refusal_members()
        now = datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles"))
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(answer_sources, "file_saved_question")):
            old = self.file_refusal(unit, now)
        waiting = for_you.read(self.config, members=members, include_running_revision=False)
        self.assertEqual(waiting.open_count, for_you.KnownOpenCount(1))
        self.assertEqual(waiting.unavailable, ())
        markup = for_you_page._render(waiting, 0, 0).decode()  # pyright: ignore[reportPrivateUsage]
        self.assertIn('data-count="1" data-refusal-read-complete', markup)
        self.assertIn('This question is not ready to answer yet. It is tried again each minute.', markup)
        self.assertIn('data-stop-at="1796490000.0"', markup)
        self.assertIn('data-for-you-close>Close item</button>', markup)
        self.assertNotIn('data-review-item-link=""', markup)
        self.assertIn('data-for-you-partial hidden', markup)
        self.assertIn('data-for-you-sources hidden', markup)
        with patch.object(staff, "snapshot", return_value=members):
            question = self.file_refusal(unit, now)
        self.assertEqual(question, old)
        snapshot = for_you.read(self.config, members=members, include_running_revision=False)
        row, = snapshot.open_rows
        self.assertEqual(snapshot.open_count, for_you.KnownOpenCount(1))
        self.assertEqual(row.key, review_items.question_record_key(question))
        route = the_list.exchange_reservation(row.key)
        assert isinstance(route, the_list.ExchangeDestination)
        self.assertEqual(row.question_href, page_frame.STUDIO_PAGE_PATH
                         + page_frame.list_item_fragment(route.destination.keeper, route.destination.number, only_item=True))
        self.assertEqual(self.store.list(), ())
        with self.assertRaisesRegex(ValueError, "Answer the question"):
            for_you.clear_card(row.clear_id)
        with patch.object(staff, "snapshot", return_value=members):
            self.assertIs(update_registration.close_refusal_questions(unit, now),
                          update_registration.RefusalQuestionClose.CLOSED)
        self.assertEqual(for_you.read(self.config, members=members, include_running_revision=False).open_rows, ())
        item = list_records.load(route.destination.keeper, f"L{route.destination.number}")
        self.assertIs(item.state, list_records.ItemState.CLOSED)

    @legacy_question_store()
    def test_unfiled_refusal_shows_the_notifier_interval(self) -> None:
        members, unit = self.refusal_members()
        timer = self.root / "notifier/refused-actions/conf"
        _ = timer.write_text("EVERY=3\n", encoding="utf-8")
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(answer_sources, "file_saved_question")):
            _ = self.file_refusal(unit, datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles")))
        row, = for_you.read(self.config, members=members, include_running_revision=False).open_rows

        self.assertIn("This question is not ready to answer yet. It is tried again every 3 minutes.",
                      for_you_page.card(row))

    @legacy_question_store()
    def test_unfiled_refusal_says_retry_is_off_when_the_scan_stops(self) -> None:
        members, unit = self.refusal_members()
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(answer_sources, "file_saved_question")):
            _ = self.file_refusal(unit, datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles")))
        row, = for_you.read(self.config, members=members, include_running_revision=False).open_rows
        timer = self.root / "notifier/refused-actions/state"
        for state in ("ENABLED=0\n", "ENABLED=0\nPAUSED=1\n"):
            with self.subTest(state=state):
                _ = timer.write_text(state, encoding="utf-8")
                markup = for_you_page.card(row)
                self.assertIn("The retry is off.", markup)
                self.assertNotIn("It is tried again", markup)
        timer.unlink()
        self.assertIn("Ask the showrunner to check the refusal scan.", for_you_page.card(row))

    def test_legacy_refusal_parked_until_delivered_still_appears_in_for_you(self) -> None:
        members, unit = self.refusal_members()
        with patch.object(staff, "snapshot", return_value=members):
            record = self.file_refusal(unit, datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles")))
        saved = the_list.refusal_studio_item(record)
        assert saved is not None
        destination, item = saved
        parked = replace(item, parked_until=list_records.ParkUntilDelivered.DELIVERED)
        with patch.object(the_list, "refusal_studio_item", return_value=(destination, parked)):
            row, = self.read().open_rows
        self.assertTrue(row.question_href)

    @legacy_question_store()
    def test_unfiled_refusal_shows_a_fault_at_the_configured_scan_count(self) -> None:
        members, unit = self.refusal_members()
        _ = write_config_fixture(self.root / "the_list.conf", "# whole: 1..\nrefusal_repair.failed_scans=2\n")
        now = datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles"))
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(answer_sources, "file_saved_question")):
            record = self.file_refusal(unit, now)
        job = refused_actions.RefusalScan(self.root / "projects", self.root / "watch", self.root / "send",
                                          staff.OWNER_MACHINE, now.timestamp(), 0, 10,
                                          refused_actions.RefusalCommandLimits(2000, 40))
        no_members = staff.StaffSnapshot(())
        with (patch.object(answer_sources, "file_saved_question", side_effect=OSError("Studio cannot save.")),
              redirect_stderr(StringIO())):
            for failures in (1, 2):
                refused_actions.scan(job, no_members)
                row, = for_you.read(self.config, members=members, include_running_revision=False).open_rows
                self.assertEqual(row.filing_failures, failures)
                markup = for_you_page.card(row)
                if failures < 2:
                    self.assertIn("It is tried again each minute.", markup)
                else:
                    self.assertIn("This question cannot be filed in Studio.", markup)
                    self.assertIn("Ask the showrunner to check the refusal scan, or close this item.", markup)
                    self.assertIn(">Close item</button>", markup, "List 595: the card offers the close it names")
        with patch.object(staff, "snapshot", return_value=members):
            refused_actions.scan(job, members)
        self.assertEqual(refused_actions.filing_failures(record), 0)
        row, = for_you.read(self.config, members=members, include_running_revision=False).open_rows
        self.assertIn("Ask a question", for_you_page.card(row))

    def test_parked_refusal_returns_to_for_you_at_its_deadline(self) -> None:
        members, unit = self.refusal_members()
        now = datetime(2026, 12, 5, 12, tzinfo=ZoneInfo("America/New_York"))
        until = now + timedelta(hours=1)
        with patch.object(staff, "snapshot", return_value=members):
            question = self.file_refusal(unit, now)
            route = the_list.exchange_reservation(update_registration.staff_question_source_key(question))
            assert isinstance(route, the_list.ExchangeDestination)
            destination = route.destination
            with patch.object(the_list, "now", return_value=now):
                _ = the_list.park(destination.keeper, f"L{destination.number}", until, source=list_records.PAGE_SOURCE)
                parked = for_you.read(self.config, members=members, include_running_revision=False)
            self.assertEqual(parked.open_rows, ())
            self.assertEqual(parked.open_count, for_you.KnownOpenCount(0))
            self.assertEqual(update_registration.read_question_record(question.path, question.owner), question)
            with patch.object(the_list, "now", return_value=until):
                due = for_you.read(self.config, members=members, include_running_revision=False)
            row, = due.open_rows
            self.assertEqual(row.key, update_registration.staff_question_source_key(question))
            self.assertEqual(due.open_count, for_you.KnownOpenCount(1))

    def test_unreadable_refusal_source_marks_the_badge_partial(self) -> None:
        owner = staff.StaffRow(staff.StaffId(fixture_runtime_id("review-owner")), "showrunner", "release",
                               staff.StaffRoot(), current_session=staff.StaffId(fixture_runtime_id("review-owner-session")))
        unit = staff.StaffRow(staff.StaffId(fixture_runtime_id("review-unit")), "unit", "report",
                              staff.ReportsTo(owner.id), current_session=staff.StaffId(fixture_runtime_id("review-unit-session")),
                              unit_type=staff.UnitDetails("direct"))
        keeper = staff.StaffRow(staff.StaffId(fixture_runtime_id("keeper")), "producer", "keeper", staff.StaffRoot(),
                                current_session=staff.StaffId(fixture_runtime_id("keeper-session")))
        members = staff.StaffSnapshot((owner, unit, keeper))
        _ = write_config_fixture(self.root / "console.conf", f"page.list.owner={keeper.id}\n")
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [member.to_json() for member in members.rows]}))
        with patch.object(staff, "snapshot", return_value=members):
            question = self.file_refusal(unit, datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles")))
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        unreadable = question.path.parent.parent.parent / "second-owner" / "questions"
        unreadable.mkdir(parents=True)
        damaged = unreadable / "question-second-refusal-damaged.md"
        _ = damaged.write_text("Unavailable record.")
        iterdir = Path.iterdir
        read_question = update_registration.read_question_record

        def entries(folder: Path) -> Iterator[Path]:
            if folder == unreadable:
                raise PermissionError("Cannot read the question directory.")
            return iterdir(folder)

        def read_record(path: Path, identity: str) -> update_registration.QuestionRecord:
            if path == damaged:
                raise PermissionError("Cannot read the question record.")
            return read_question(path, identity)

        for target, method, failure in ((Path, "iterdir", entries),
                                        (update_registration, "read_question_record", read_record)):
            with self.subTest(method=method), patch.object(target, method, autospec=True, side_effect=failure):
                snapshot = for_you.read(self.config, members=members)
                row, = snapshot.open_rows
                self.assertEqual(row.key, key)
                self.assertEqual(row.question_href, page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(
                    route.destination.keeper, route.destination.number, only_item=True))
                self.assertEqual(snapshot.open_count, for_you.PartialOpenCount(
                    1, (for_you.ForYouCountPart.REFUSAL_QUESTIONS,)))
                markup = for_you_page._render(snapshot, 0, 0).decode()  # pyright: ignore[reportPrivateUsage]
                self.assertIn('data-count="1"', markup)
                self.assertNotIn(' data-refusal-read-complete', markup)

    def test_unreadable_studio_item_keeps_every_card_and_names_the_item(self) -> None:
        self.check_unreadable_studio_item(False)

    def test_unreadable_item_of_an_old_question_keeps_every_card(self) -> None:
        self.check_unreadable_studio_item(True)

    def check_unreadable_studio_item(self, legacy: bool) -> None:
        members, unit = self.refusal_members()
        _ = self.add_action(f"access-{legacy}")
        with legacy_question_store() if legacy else nullcontext(), patch.object(staff, "snapshot", return_value=members):
            question = self.file_refusal(unit, datetime(2026, 12, 5, 9, tzinfo=ZoneInfo("America/Los_Angeles")))
        key = update_registration.staff_question_source_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        identity = f"L{route.destination.number}"
        item_path = list_records.folder(route.destination.keeper) / f"{identity}.md"
        before = for_you.read(self.config, members=members, include_running_revision=False)
        self.assertEqual(before.unavailable, ())
        load = list_records.load

        def damaged(keeper: staff.StaffId, name: str, *, sources: list[Path] | None = None) -> list_records.ListItem:
            if name == identity:
                raise list_records.ListError(f"{identity}: invalid List item: line 14 has no exchange id.")
            return load(keeper, name, sources=sources)

        with patch.object(list_records, "load", side_effect=damaged):
            snapshot = for_you.read(self.config, members=members, include_running_revision=False)
        self.assertEqual([row.key for row in snapshot.open_rows], [row.key for row in before.open_rows])
        source, = snapshot.unavailable
        self.assertEqual(source.source, f"Studio: List item {identity} could not be read: line 14 has no exchange id")
        self.assertEqual(snapshot.open_count, for_you.PartialOpenCount(
            len(before.open_rows), (for_you.ForYouCountPart.REFUSAL_QUESTIONS,)))
        with patch.object(list_records, "load", side_effect=PermissionError(13, "Permission denied", str(item_path))):
            source, = for_you.read(self.config, members=members, include_running_revision=False).unavailable
        self.assertEqual(source.source, f"Studio: List item {identity} could not be read: Permission denied")
        if legacy:
            return
        self.assertEqual(question.path, item_path)
        _ = item_path.write_text("Damaged record.", encoding="utf-8")
        snapshot = for_you.read(self.config, members=members, include_running_revision=False)
        self.assertTrue(any(source.source.startswith(f"Studio: List item {identity} could not be read")
                            for source in snapshot.unavailable), snapshot.unavailable)
        self.assertEqual([row.title for row in snapshot.open_rows], ["Restore access"])

    def write_comparison(self, machines: str = "", due: str = "9999999999", *,
                         running_paths: dict[str, str] | None = None,
                         probes: dict[str, bool] | None = None, revision: str = "a" * 40) -> None:
        suffix = "" if revision == "a" * 40 else f"-{revision[:7]}"
        expected = rebuild_row.ExpectedSystems(
            revision, (str(self.root / "nixos"), "main", "natedev", "MacBook-Pro"),
            f"/nix/store/expected-linux{suffix}", f"/nix/store/expected-mac{suffix}")
        outcomes = rebuild_row.RunningSystemProbes(True, True) if probes is None else rebuild_row.RunningSystemProbes.decode(probes)
        observed = {
            machine: f"/nix/store/older-{machine}" if f"rebuild {machine}" in machines else expected.path_for(machine)
            for machine in rebuild_row.MACHINES if outcomes.succeeded(machine)
        }
        observed.update(running_paths or {})
        details = comparison_cache_details(expected, observed, outcomes)
        _ = self.cache.write_text(f"{machines}\n{due}\n\n{details}\n", encoding="utf-8")

    def read(self) -> for_you.ForYouSnapshot:
        return for_you.read(self.config)

    def nix_path(self, command: list[str], natedev: str, mac: str) -> str:
        expression = command[-1]
        if "nixosConfigurations." in expression:
            self.assertNotIn("darwinConfigurations.", expression)
            return json.dumps(natedev)
        self.assertIn("darwinConfigurations.", expression)
        return json.dumps(mac)

    def add_action(self, dedupe: str = "access", *, reason: str = "The login requires the user.") -> str:
        return self.store.add(title="Restore access", command="github-warmup", machine="mac", cwd="/fixture/repo",
                              requested_by="staff-a", reason=reason, waits="Release",
                              concerns="console", dedupe_key=dedupe).key

    def github_observation_folder(self) -> Path:
        folder = self.root / "github-unlock"
        folder.mkdir()
        _ = write_config_fixture(self.root / "accounts.conf", "github_unlock_remote_read_minutes=10\ngithub_unlock_days=1")
        _ = self.enterContext(patch.object(github_unlock, "_state_dir", return_value=folder))
        _ = self.enterContext(patch.object(github_unlock, "_machine_names", return_value=("natedev", "mac")))
        return folder

    def test_the_github_check_completes_the_card_for_its_machine(self) -> None:
        folder = self.github_observation_folder()
        key = self.add_action("github-access")
        filed = datetime.fromisoformat(self.store.get(key).created_at)
        warm = github_unlock.UnlockObservation(filed, 3600, github_unlock.SshCache.WARM, filed + timedelta(seconds=1))
        _ = (folder / "natedev.json").write_text(warm.json_line())
        self.assertEqual([row.key for row in for_you.read_for_console().open_rows], [key])
        _ = (folder / "mac.json").write_text(warm.json_line())
        self.assertEqual(for_you.read_for_console().open_rows, ())
        self.assertEqual(self.store.get(key).status, "done")
        self.assertNotEqual(self.add_action("github-access"), key)

    def test_a_saved_warm_check_before_filing_keeps_the_card_open(self) -> None:
        folder = self.github_observation_folder()
        key = self.add_action("github-access")
        filed = datetime.fromisoformat(self.store.get(key).created_at)
        before = filed - timedelta(seconds=1)
        warm = github_unlock.UnlockObservation(before, 3600, github_unlock.SshCache.WARM, before)
        mac = folder / "mac.json"
        for checked_at in (before, filed):
            with self.subTest(checked_at=checked_at):
                _ = mac.write_text(replace(warm, checked_at=checked_at).json_line())
                self.assertEqual([row.key for row in for_you.read_for_console().open_rows], [key])
        locked = replace(warm, checked_at=filed + timedelta(seconds=1), ssh_key_cached=github_unlock.SshCache.COLD)
        _ = mac.write_text(locked.json_line())
        self.assertEqual([row.key for row in for_you.read_for_console().open_rows], [key])
        self.assertEqual(self.store.get(key).status, "open")

    def test_clear_keeps_the_rebuild_need_and_hides_only_the_cleared_occurrence(self) -> None:
        need.add_need("natedev", "b" * 40, "Apply the first change.", "console", "release")
        before, = for_you.read_for_console().open_rows
        for_you.clear_card(before.clear_id)
        for_you.clear_card(before.clear_id)
        after = for_you.read_for_console()
        self.assertEqual((after.open_rows, after.open_count), ((), for_you.KnownOpenCount(0)))
        self.assertEqual(len(need.read_needs()), 1)
        self.assertEqual(self.read().open_rows, ())

        need.add_need("natedev", "c" * 40, "Apply the next change.", "console", "release")
        next_card, = for_you.read_for_console().open_rows
        self.assertNotEqual(next_card.clear_id, before.clear_id)
        for_you.clear_card(before.clear_id)
        self.assertEqual(for_you.read_for_console().open_rows, (next_card,))

    def test_cleared_request_stays_hidden_during_a_comparison_cache_failure(self) -> None:
        need.add_need("natedev", "b" * 40, "Apply the change.", "console", "release")
        before, = for_you.read_for_console().open_rows
        for_you.clear_card(before.clear_id)

        self.cache.unlink()
        self.assertEqual(self.read().open_rows, ())
        self.assertEqual(len(need.read_needs()), 1)
        after = for_you.read_for_console()
        self.assertEqual(after.open_rows, ())
        self.assertEqual(after.count_with_current_stores(), for_you.KnownOpenCount(0))

    def test_a_cleared_comparison_card_returns_as_a_new_card_after_rollback(self) -> None:
        self.write_comparison("rebuild mac")
        first = datetime.fromisoformat("2026-11-19T01:00:00+00:00")
        with patch.object(for_you, "datetime", Mock(wraps=datetime, now=Mock(return_value=first))):
            before, = for_you.read_for_console().open_rows
        self.assertEqual(before.created_at, first.isoformat())
        for_you.clear_card(before.clear_id)

        self.cache.unlink()
        self.assertEqual(for_you.read_for_console().open_rows, ())
        self.write_comparison("rebuild mac")
        self.assertEqual(for_you.read_for_console().open_rows, ())

        self.write_comparison()
        self.assertEqual(for_you.read_for_console().open_rows, ())

        self.write_comparison("rebuild mac")
        later = first + timedelta(days=2)
        with patch.object(for_you, "datetime", Mock(wraps=datetime, now=Mock(return_value=later))):
            after, = for_you.read_for_console().open_rows
        self.assertEqual(after.created_at, later.isoformat())
        self.assertEqual(after.key, before.key)
        self.assertNotEqual(after.clear_id, before.clear_id)
        for_you.clear_card(before.clear_id)
        self.assertEqual(for_you.read_for_console().open_rows, (after,))

    def test_cleared_comparison_card_returns_when_the_expected_path_changes(self) -> None:
        for machine, rebuilt in (("mac", False), ("natedev", True)):
            with self.subTest(machine=machine, rebuilt=rebuilt):
                old_need = f"rebuild {machine}"
                self.write_comparison(old_need)
                before, = for_you.read_for_console().open_rows
                for_you.clear_card(before.clear_id)

                running_paths: dict[str, str] = {}
                if rebuilt:
                    self.write_comparison()
                    running_paths[machine] = "/nix/store/expected-linux"
                self.write_comparison(old_need, running_paths=running_paths, revision="b" * 40)
                after, = for_you.read_for_console().open_rows
                self.assertEqual(after.key, before.key)
                self.assertNotEqual(after.clear_id, before.clear_id)

    def test_clear_rejects_the_card_seen_before_a_request_changed(self) -> None:
        initial_reason = "The login requires the user."
        initial_decision = WordDecision("The team can verify access.", "The team checks access.", "The release waits.")
        initial_tab = "Release"

        def file_action(reason: str, decision: WordDecision, tab: str) -> str:
            return self.store.add(title="Restore access", command="go", machine="mac", cwd="/fixture/repo",
                                  requested_by="staff-a", reason=reason, waits="Release",
                                  concerns="console", dedupe_key="access", decision=decision, tab=tab).key

        for field, reason, decision, tab in (
            ("reason", "The login now blocks another step.", initial_decision, initial_tab),
            ("decision", initial_reason, replace(initial_decision, if_nothing="The release checks wait."), initial_tab),
            ("tab", initial_reason, initial_decision, "Hana"),
        ):
            with self.subTest(field=field):
                key = file_action(initial_reason, initial_decision, initial_tab)
                before, = for_you.read_for_console().open_rows
                self.assertEqual(file_action(reason, decision, tab), key)
                after, = for_you.read_for_console().open_rows
                for clear_id in (before.clear_id, before.key):
                    with self.subTest(clear_id=clear_id), self.assertRaisesRegex(ActionStoreError, "card changed"):
                        for_you.clear_card(clear_id)
                self.assertEqual(for_you.read_for_console().open_rows, (after,))
                self.assertEqual((after.reason, after.decision, after.tab), (reason, decision, tab))
                for_you.clear_card(after.clear_id)
                self.assertEqual(self.store.get(key).status, "done")

    def test_shared_reader_hides_and_excludes_a_cleared_rebuild(self) -> None:
        need.add_need("natedev", "b" * 40, "Apply the change.", "console", "release")
        row, = self.read().open_rows
        for_you.clear_card(row.clear_id)
        snapshot = self.read()
        self.assertEqual(snapshot.rows, ())
        self.assertEqual(snapshot.status_line_actions().other_count, 0)
        self.assertEqual(for_you_count.global_action_count(self.config), "0")
        self.assertEqual(len(need.read_needs()), 1)

    def test_word_card_names_the_tab_where_the_user_types(self) -> None:
        record = self.store.add(title="Hana waits for your word", command="yes (type in the hana tab)",
                                machine="natedev", cwd="/fixture/repo", requested_by="staff-a",
                                reason="The user must answer.", waits="Release", concerns="hana",
                                dedupe_key="hana-word-release")
        row = for_you.action_row(record, "Alice")
        self.assertEqual(row.card_kind.direction, "Type in the hana tab.")
        self.assertEqual(row.card_kind.close_line(row.machine), "You clear this card when it is done.")

    def review_card(self, row: for_you.ForYouRow) -> str:
        members = staff.snapshot()
        inputs = review_page.ReviewBodyInputs(change_page.ReviewBrowser("fixture"), members, 4,
                                              {}, ZoneInfo("America/Los_Angeles"), staff_names.StaffNames(members))
        return review_page.details(for_you.review_item(row, members), inputs)

    def test_row_waits_from_the_original_request_time(self) -> None:
        key = self.add_action()
        saved = replace(self.store.get(key), created_at="2026-11-19T01:00:00+00:00",
                        updated_at="2026-11-20T01:00:00+00:00")
        path = self.store.folder / f"{key.removeprefix('action/')}.json"
        _ = path.write_text(json.dumps(saved.record_fields()), encoding="utf-8")
        row, = self.read().open_rows

        markup = for_you_page.card(row)

        self.assertIn('data-stop-at="1795050000.0"', markup)
        self.assertRegex(markup, r'<dt>Waits</dt><dd><span class="stop-waits old-request">[0-9]+ (?:days|h)</span>')
        stamp = '<time datetime="2026-11-19T01:00:00+00:00">Nov 18, 2026, 17:00 PST</time>'
        self.assertIn(f'<dl class="page-state"><dt>Asked at</dt><dd>{stamp}</dd><dt>Machine</dt>', self.review_card(row))

    def test_stored_action_with_a_bad_creation_time_shows_not_recorded(self) -> None:
        _ = self.github_observation_folder()
        key = self.add_action("github-access")
        other = self.add_action("other")
        saved = self.store.get(key)
        path = self.store.folder / f"{key.removeprefix('action/')}.json"
        for value in ("bad time", "2026-11-19T01:00:00", None):
            with self.subTest(value=value):
                _ = path.write_text(json.dumps({**saved.record_fields(), "created_at": value}), encoding="utf-8")
                with patch.object(github_unlock, "has_warm_observation_after") as observation:
                    snapshot = for_you.read_for_console()
                observation.assert_not_called()
                self.assertEqual(snapshot.unavailable, ())
                self.assertEqual(snapshot.open_count, for_you.KnownOpenCount(2))
                rows = {row.key: row for row in snapshot.open_rows}
                self.assertEqual(set(rows), {key, other})
                self.assertNotIn("data-stop-at=", for_you_page.card(rows[key]))
                self.assertIn("data-stop-at=", for_you_page.card(rows[other]))
                status = for_you.read_for_status_line(self.config)
                self.assertEqual(status.open_count, for_you.UnavailableOpenCount())
                self.assertIs(status.status_line_actions().other_count, for_you.OtherActionCountUnavailable.UNAVAILABLE)

    def complete_need(self, machine: need.Machine = "natedev", *, commit: str = "c" * 40,
                      reason: str = "Apply completed settings.", at: str = "2026-11-17T12:00:00Z") -> Path:
        need.add_need(machine, commit, reason, "console", "staff-a")
        folder = need.needs_folder()
        source = folder / f"{machine}-{commit}.json"
        value = cast(dict[str, object], json.loads(source.read_text()))
        value["created_at"] = "2026-11-10T12:00:00+00:00"
        value["cleared_by"] = f"{at} switch 1 abc /nix/store/system"
        _ = source.write_text(json.dumps(value))
        (folder / "done").mkdir(exist_ok=True)
        return source.rename(folder / "done" / source.name)

    def test_empty_sources_have_known_zero_without_store_creation(self) -> None:
        snapshot = self.read()
        self.assertEqual(snapshot.rows, ())
        self.assertEqual(snapshot.unavailable, ())
        self.assertEqual(snapshot.open_count, for_you.KnownOpenCount(0))
        self.assertFalse(self.store.folder.exists())
        self.assertFalse(need.needs_folder().exists())

    def test_agent_actions_preserve_status_evidence_and_display_name(self) -> None:
        first = self.add_action()
        decision = WordDecision("The team can publish the release.", "The team runs the release checks.",
                                "The release waits.")
        second = self.store.add(title="Release waits for your word", command="go", machine="mac", cwd="/fixture/repo",
                                requested_by="staff-a", reason="Only you can approve the release.", waits="Release",
                                concerns="console", dedupe_key="release", decision=decision, tab="release").key
        third = self.add_action("another")
        service = self.store.add(title="Allow AWS price reads", command="allow", machine="natedev", cwd="/fixture/repo",
                                 requested_by=PRICE_READ_REQUESTER, reason="AWS refused price reads.", waits="Price reads",
                                 concerns="aws", dedupe_key="aws-price-read", completion="automatic",
                                 decision=decision, tab="release")
        _ = self.store.mark_done(second, evidence="Confirmed by the user.")
        _ = self.store.withdraw(third, requested_by="staff-a", reason="The release was cancelled.")
        _ = self.store.mark_done(service.key, evidence="Price reads work.")
        rows = {row.key: row for row in self.read().rows}
        self.assertEqual(rows[first].requested_by, "Alice")
        self.assertEqual(rows[first].command, "github-warmup")
        self.assertEqual((rows[first].decision, rows[first].tab), (None, ""))
        self.assertEqual(rows[second].status, "done")
        self.assertEqual(rows[second].evidence, "Confirmed by the user.")
        self.assertEqual((rows[second].decision, rows[second].tab), (decision, "release"))
        self.assertEqual(rows[third].status, "withdrawn")
        self.assertIn("cancelled", rows[third].evidence)
        self.assertEqual((rows[service.key].decision, rows[service.key].tab), (None, ""))
        self.assertEqual(rows[service.key].reason, service.reason)
        self.assertEqual(self.read().open_count, for_you.KnownOpenCount(1))

    def test_rebuild_needs_group_by_machine_and_include_every_request(self) -> None:
        need.add_need("natedev", "a" * 40, "Apply setting A.", "staff-a", "staff-a")
        need.add_need("natedev", "b" * 40, "Apply setting B.", "console", "staff-b")
        need.add_need("mac", "a" * 40, "Apply Mac settings.", "", "staff-a")
        self.write_comparison("rebuild natedev")
        snapshot = self.read()
        self.assertEqual(len(snapshot.rows), 2)
        rows = {row.key: row for row in snapshot.rows}
        local = rows["rebuild/natedev"]
        self.assertEqual(len(local.requests), 2)
        self.assertEqual(local.requests[0].requested_by, "Alice")
        self.assertEqual({request.reason for request in local.requests}, {"Apply setting A.", "Apply setting B."})
        self.assertIn("console", local.waits)
        self.assertEqual(local.command, "rebuild")
        self.assertEqual(local.cwd, str(self.root / "nixos"))
        self.assertEqual((local.decision, local.tab), (None, ""))
        self.assertEqual(rows["rebuild/mac"].waits, "Not recorded")
        self.assertEqual(snapshot.open_count, for_you.KnownOpenCount(2))

    def test_current_comparison_alone_creates_open_machine_row(self) -> None:
        running = "/nix/store/running-mac"
        changes = rebuild_row.changes_path(self.cache)
        generation = for_you.comparison_path(self.store.folder, "mac")
        self.assertEqual(self.read().open_rows, ())
        self.assertFalse(generation.parent.exists())
        self.assertFalse(self.store.folder.exists())
        self.write_comparison("rebuild mac", running_paths={"mac": running})
        snapshot = for_you.read(self.config, read_only=True, members=staff.snapshot())
        self.assertFalse(generation.parent.exists())
        self.assertEqual(snapshot.rows[0].created_at, "")
        self.assertNotIn("data-stop-at=", for_you_page.card(snapshot.rows[0]))
        self.assertIn("<dt>Asked at</dt><dd>Not recorded</dd>", self.review_card(snapshot.rows[0]))

        first = datetime.fromisoformat("2026-11-19T01:00:00+00:00")
        with patch.object(for_you, "datetime", Mock(wraps=datetime, now=Mock(return_value=first))):
            detected, = self.read().rows
        self.assertEqual(detected.created_at, first.isoformat())
        self.assertEqual(detected.reason, rebuild_row.CHANGES_NOT_READ)
        self.assertFalse(self.store.folder.exists())
        saved = generation.stat()
        with patch.object(atomic_file, "write_text_atomic", side_effect=AssertionError("Read-only write")):
            existing, = for_you.read(self.config, read_only=True, members=staff.snapshot()).rows
        self.assertEqual(existing.created_at, first.isoformat())
        at = "2026-11-21T12:00:00Z"
        commits = (rebuild_row.Change("a" * 40, at, "Update the editor", ""),
                   rebuild_row.Change("c" * 40, at, "Update the shell", ""))
        comparison = rebuild_row.ComparedChanges(running, "b" * 40, "a" * 40, commits)
        _ = changes.write_text(json.dumps({"mac": asdict(comparison)}), encoding="utf-8")
        snapshot = self.read()
        self.assertEqual(snapshot.rows[0].key, "rebuild/mac")
        self.assertEqual(snapshot.rows[0].status, "open")
        self.assertEqual(snapshot.rows[0].requests, ())
        self.assertEqual(snapshot.rows[0].reason, "Update the editor · Update the shell")
        self.assertEqual(snapshot.rows[0].created_at, first.isoformat())
        self.assertEqual(generation.stat().st_mtime_ns, saved.st_mtime_ns)
        markup = for_you_page.card(snapshot.rows[0], today=first + timedelta(hours=25))
        self.assertIn('data-stop-at="1795050000.0"', markup)
        self.assertIn('<span class="stop-waits old-request">25 h</span>', markup)
        stamp = '<time datetime="2026-11-19T01:00:00+00:00">Nov 18, 2026, 17:00 PST</time>'
        self.assertIn(f"<dt>Asked at</dt><dd>{stamp}</dd>", self.review_card(snapshot.rows[0]))
        self.assertEqual(snapshot.open_count, for_you.KnownOpenCount(1))

        self.write_comparison()
        self.assertEqual(self.read().open_rows, ())
        self.write_comparison("rebuild mac", running_paths={"mac": running})
        later = first + timedelta(days=3)
        with patch.object(for_you, "datetime", Mock(wraps=datetime, now=Mock(return_value=later))):
            reopened, = self.read().open_rows
        self.assertEqual(reopened.created_at, later.isoformat())
        self.assertNotEqual(reopened.clear_id, detected.clear_id)

    def test_completed_needs_leave_for_you_and_do_not_set_the_age(self) -> None:
        _ = self.complete_need()
        snapshot = self.read()
        self.assertEqual(snapshot.rows, ())
        self.assertEqual(snapshot.open_count, for_you.KnownOpenCount(0))
        need.add_need("natedev", "b" * 40, "Apply new settings.", "console", "staff-a")
        need.add_need("natedev", "d" * 40, "Apply the oldest open request.", "console", "staff-a")
        oldest = "2026-11-18T12:00:00+00:00"
        for commit, at in (("d" * 40, oldest), ("b" * 40, "2026-11-19T12:00:00+00:00")):
            source = need.needs_folder() / f"natedev-{commit}.json"
            value = cast(need.NeedRecord, json.loads(source.read_text()))
            value["created_at"] = at
            _ = source.write_text(json.dumps(value))
        row, = self.read().rows
        self.assertEqual(row.status, "open")
        self.assertEqual([request.reason for request in row.requests],
                         ["Apply the oldest open request.", "Apply new settings."])
        self.assertEqual(row.requested_by, "Alice")
        self.assertEqual(row.created_at, oldest)
        self.assertIn(f'<dt>Asked at</dt><dd><time datetime="{oldest}">Nov 18, 2026, 04:00 PST</time></dd>',
                      self.review_card(row))
        self.assertEqual(for_you.review_item(row, staff.snapshot()).times.filed,
                         datetime.fromisoformat(oldest))

    def test_rebuild_card_shows_why_and_a_legacy_request_without_a_reason(self) -> None:
        need.add_need("natedev", "a" * 40, "Let you see when the <toolchain> test fails.", "console", "staff-a")
        need.add_need("natedev", "b" * 40, "Old text.", "console", "staff-a")
        source = need.needs_folder() / f"natedev-{'b' * 40}.json"
        value = cast(dict[str, object], json.loads(source.read_text()))
        del value["reason"]
        _ = source.write_text(json.dumps(value))
        row, = self.read().rows
        markup = self.review_card(row)
        self.assertIn("<h3>Why</h3>", markup)
        self.assertIn('<span class="rebuild-secondary">No reason given</span>', markup)
        self.assertIn("Let you see when the &lt;toolchain&gt; test fails.", markup)
        self.assertIn("<dt>Asked by</dt><dd>Alice</dd>", markup)
        self.assertIn("The running revision is unknown.", markup)
        self.assertEqual(markup.count(" · <time datetime="), 2)
        self.assertNotIn("Evidence", markup)

    def test_rebuild_details_shows_completed_history_once_newest_first(self) -> None:
        old = self.complete_need(reason="Older request", at="2026-11-19T12:00:00+00:00")
        _ = self.complete_need("mac", reason="Newest request", at="2026-11-19T09:00:00-04:00")
        _ = old.with_name("duplicate.json").write_text(old.read_text())
        body = change_browser.render_rebuilds().decode()
        self.assertIn("Completed requests", body)
        self.assertLess(body.index("Newest request"), body.index("Older request"))
        self.assertEqual(body.count("Older request"), 1)
        self.assertEqual(body.count("Newest request"), 1)
        self.assertIn('data-count="0" data-label=""', body)

    def test_rebuild_details_names_bad_archive_and_keeps_valid_rows(self) -> None:
        completed = self.complete_need()
        _ = completed.with_name("bad<&>.json").write_text("{")
        need.add_need("natedev", "d" * 40, "Apply open settings.", "staff-a")
        body = change_browser.render_rebuilds().decode()
        self.assertIn("Apply open settings.", body)
        self.assertIn("Apply completed settings.", body)
        self.assertEqual(body.count("Cannot read completed request bad&lt;&amp;&gt;.json."), 1)

    def test_rebuild_details_skips_archive_that_exceeds_recursion_limit(self) -> None:
        completed = self.complete_need()
        depth = 10_000
        _ = completed.with_name("deep.json").write_text("[" * depth + "]" * depth)
        body = change_browser.render_rebuilds().decode()
        self.assertIn("Apply completed settings.", body)
        self.assertEqual(body.count("Cannot read completed request deep.json."), 1)

    def test_rebuild_requests_keep_a_legacy_time_and_a_time_with_offset(self) -> None:
        for commit, time in (("a" * 40, "2026-11-19T01:00:00"), ("b" * 40, "2026-11-19T00:00:00-02:00")):
            need.add_need("natedev", commit, "Apply settings.", "staff-a")
            path = need.needs_folder() / f"natedev-{commit}.json"
            record = cast(need.NeedRecord, json.loads(path.read_text()))
            record["created_at"] = time
            _ = path.write_text(json.dumps(record))
        snapshot = self.read()
        row, = snapshot.rows
        self.assertEqual(snapshot.unavailable, ())
        self.assertEqual(row.created_at, "2026-11-19T01:00:00+00:00")
        self.assertEqual([request.created_at for request in row.requests],
                         ["2026-11-19T01:00:00+00:00", "2026-11-19T00:00:00-02:00"])
        markup = for_you_page.card(row)
        self.assertEqual(markup.count("data-stop-at="), 1)
        self.assertIn('data-stop-at="1795050000.0"', markup)
        stamp = '<time datetime="2026-11-19T01:00:00+00:00">Nov 18, 2026, 17:00 PST</time>'
        self.assertIn(f'<dl class="page-state"><dt>Asked at</dt><dd>{stamp}</dd><dt>Machine</dt>', self.review_card(row))

    def test_damaged_open_record_keeps_valid_requests_and_marks_the_count(self) -> None:
        _ = self.add_action()
        need.add_need("mac", "a" * 40, "Apply settings.", "staff-a")
        self.assertEqual(self.read().open_count, for_you.KnownOpenCount(2))
        _ = (need.needs_folder() / "bad.json").write_text("{")
        snapshot = self.read()
        issue, = snapshot.unavailable
        self.assertIn("Rebuild request bad.json", issue.reason)
        self.assertEqual(snapshot.open_count, for_you.PartialOpenCount(2, (for_you.ForYouCountPart.REBUILD_REQUESTS,)))
        self.assertEqual(snapshot.status_line_actions(), for_you.StatusLineActions(1, partial=True))
        self.assertEqual(next(row for row in snapshot.rows if row.kind == "rebuild").requests[0].reason, "Apply settings.")

    def test_damaged_request_counts_the_readable_machine_in_the_same_payload(self) -> None:
        self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})
        folder = need.needs_folder()
        folder.mkdir()
        _ = (folder / "bad.json").write_text("{")
        commit = "a" * 40
        machines: tuple[need.Machine, ...] = ("mac", "natedev")
        for machine in machines:
            with self.subTest(machine=machine):
                need.add_need(machine, commit, "Apply settings.", "staff-a")
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("stale")), (1, True))
                self.assertEqual([row["key"] for row in payload["entries"]], [f"rebuild/{machine}"])
                (folder / f"{machine}-{commit}.json").unlink()
        payload = self.console_payload()
        self.assertIs(payload["available"], True)
        assert payload["available"] is True
        self.assertEqual((payload["count"], payload.get("stale"), payload["entries"]), (0, True, []))

    def test_unreadable_mac_request_returns_a_partial_zero(self) -> None:
        commit = "a" * 40
        need.add_need("mac", commit, "Apply settings.", "staff-a")
        self.assertEqual(self.console_payload().get("count"), 1)
        _ = (need.needs_folder() / f"mac-{commit}.json").write_text("{")
        self.assertEqual(self.console_payload(), {
            "available": True, "count": 0, "entries": [], "stale": True, "partial": True,
            "kept_parts": (for_you.ForYouCountPart.REBUILD_REQUESTS,), "unavailable": ["rebuild needs"],
        })

    def test_mac_status_line_reads_the_partial_count(self) -> None:
        for fields, expected in (
            ({"available": False, "partial": True, "other_count": 1}, for_you.StatusLineActions(1, partial=True)),
            ({"available": True, "count": 1, "rebuild_machines": ["mac"]}, for_you.StatusLineActions()),
        ):
            with self.subTest(fields=fields), patch("scripts.review_links.for_you._console_count_payload", return_value=fields):
                self.assertEqual(for_you.console_status_line_actions(), expected)

    def refresh_with_revision_history(self, listing: str, *, dirty: bool = False) -> None:
        self.cache.unlink()
        running = "/nix/store/running-linux"
        configured = "87bbeb2" + "0" * 33
        switched = "03c7c81" + "0" * 33

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            if command[0] == "git":
                if command[3] == "show":
                    return configured
                self.assertEqual(command[-1], f"{switched}..{configured}")
                result = subprocess.CompletedProcess(command, 0, listing + "\n", "")
                with patch("subprocess.run", return_value=result):
                    return rebuild_row.command_output(command)
            if command[0] == "nix":
                return self.nix_path(command, "/nix/store/expected-linux", "/nix/store/expected-mac")
            if command[0] == "sh":
                revision = switched + "-dirty" if dirty else switched
                return self.switch_probe(running, 1, revision)
            return running if command[0] == "realpath" else "/nix/store/expected-mac"

        rebuild_row.write(self.config, run, clock=lambda: 9_999_999_900)
        rebuild_row.write_changes(self.config, run)

    def test_comparison_uses_commit_subjects_after_a_need_completes(self) -> None:
        _ = self.complete_need()
        at = "2026-11-21T12:00:00Z"
        self.refresh_with_revision_history(
            f"{'87bbeb2' + '0' * 33}\x1f{at}\x1fUpdate the editor\x1f\n"
            + f"{'b722af7' + '0' * 33}\x1f{at}\x1fUpdate the shell\x1f")
        row, = self.read().rows
        self.assertEqual(row.status, "open")
        self.assertEqual(row.requested_by, "")
        self.assertEqual(row.reason, "Update the editor · Update the shell")
        self.assertEqual(row.requests, ())
        self.assertEqual(row.evidence, "")

    def test_comparison_names_known_revisions_when_commit_history_is_unavailable(self) -> None:
        self.refresh_with_revision_history("")
        row, = self.read().rows
        self.assertEqual(row.running_revision, "03c7c81" + "0" * 33)

    @staticmethod
    def switch_probe(running: str, generation: int, revision: str) -> str:
        return (f"{running}\nactivated 2026-11-19T13:00:00Z 100\n"
                f"generation system-{generation}-link 2026-11-19T12:59:59Z 101\n--- generations ---\n"
                f"2026-11-19T13:00:01Z switch system-{generation}-link {revision} {running}")

    def test_refresh_uses_active_switch_or_embedded_revision(self) -> None:
        covered, other, configured, embedded, unrelated = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)
        need.add_need("natedev", covered, "Show the completed request.", "console", "staff-a")
        need.add_need("natedev", other, "Keep the newer request open.", "console", "staff-a")
        need.add_need("mac", covered, "Show the result on the Mac.", "console", "staff-a")
        local, mac = "/nix/store/live-natedev", "/nix/store/live-mac"
        log = f"2026-11-19T13:00:00Z switch system-281-link {unrelated} /nix/store/older"
        mac_switch = self.switch_probe(mac, 10, unrelated)
        probes = {"natedev": self.switch_probe(local, 282, configured),
                  "mac": mac_switch.replace(mac + "\n", f"{mac}\nrevision {embedded}-dirty\n", 1)}
        checked: list[tuple[str, str]] = []

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            match command[0], command[3] if len(command) > 3 else "":
                case "git", "show":
                    return "" if "--name-only" in command else configured
                case "git", "merge-base":
                    commit, revision = command[-2:]
                    checked.append((commit, revision))
                    return covered if commit == covered and revision in (configured, embedded) else unrelated
                case "git", "log":
                    return ""
                case "git", _:
                    self.fail(f"Unexpected Git command: {command}")
                case "nix", _:
                    return self.nix_path(command, local, "/nix/store/expected-mac")
                case "realpath", _:
                    return local
                case "sh", _:
                    return probes["natedev"]
                case "ssh", _:
                    return probes["mac"] if len(command) == 5 and "configuration-revision" in command[-1] else mac
                case _:
                    self.fail(f"Unexpected command: {command}")

        self.cache.unlink()
        rebuild_row.write(self.config, run, clock=lambda: 9_999_999_900)
        rebuild_row.write_changes(self.config, run)
        rows = {row.machine: row for row in self.read().rows}
        self.assertEqual(rows["natedev"].running_revision, configured)
        self.assertEqual([request.reason for request in rows["natedev"].requests], ["Keep the newer request open."])
        self.assertEqual(rows["mac"].running_revision, embedded + "-dirty")
        self.assertEqual(len(rows["mac"].requests), 1)
        self.assertEqual(checked, [(covered, configured), (other, configured)])
        self.assertEqual([record["machine"] for record in need.read_completed_needs()], ["natedev"])

        probes["mac"] = f"{mac}\nrevision {embedded}\n--- generations ---\n{log}"
        rebuild_row.write_changes(self.config, run)
        rows = {row.machine: row for row in self.read().rows}
        self.assertEqual(rows["mac"].running_revision, embedded)
        self.assertEqual(rows["mac"].requests, ())
        self.assertEqual(checked[-1], (covered, embedded))
        self.assertEqual({record["machine"] for record in need.read_completed_needs()}, {"natedev", "mac"})

    def test_unlogged_generation_keeps_open_request_and_unknown_revision(self) -> None:
        commit = "a" * 40
        need.add_need("natedev", commit, "Show the build result.", "staff-a")
        running, mac = "/nix/store/linux", "/nix/store/mac"

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            if command[0] == "git":
                self.assertEqual(command[3], "show")
                return commit
            if command[0] == "nix":
                return self.nix_path(command, running, mac)
            if command[0] == "realpath":
                return running
            if command[0] == "sh":
                return (f"{running}\nactivated 2026-11-19T13:00:00Z 200\n"
                        "generation system-43-link 2026-11-19T12:59:59Z 201\n--- generations ---\n"
                        f"2026-11-19T12:59:01Z switch system-42-link {commit} {running}")
            return mac

        self.cache.unlink()
        rebuild_row.write(self.config, run, clock=lambda: 9_999_999_900)
        rebuild_row.write_changes(self.config, run)
        row, = self.read().rows
        self.assertEqual(row.running_revision, "")
        self.assertEqual([request.reason for request in row.requests], ["Show the build result."])
        self.assertEqual(need.read_completed_needs(), ())
        names = staff.snapshot()
        inputs = review_page.ReviewBodyInputs(change_page.ReviewBrowser("fixture"), names, 4,
                                              {}, ZoneInfo("America/Los_Angeles"), staff_names.StaffNames(names))
        markup = review_page.details(for_you.review_item(row, names), inputs)
        self.assertIn("The running revision is unknown.", markup)

    def test_a_damaged_observation_keeps_the_other_machines_running_revision(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(f"rebuild {machine}")
                answer = rebuild_row.read(self.config)
                revision = "b" * 40
                change = rebuild_row.ComparedChanges(answer.running_paths[machine], revision, "a" * 40, ())
                _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({machine: asdict(change)}))
                row, = self.read().rows
                self.assertEqual(row.running_revision, revision)

                other = "mac" if machine == "natedev" else "natedev"
                other_observation = rebuild_row.observed_need_path(self.cache, other)
                _ = other_observation.write_text("{", encoding="utf-8")
                try:
                    with redirect_stderr(StringIO()):
                        snapshot = self.read()
                finally:
                    other_observation.unlink()
                row, = snapshot.rows
                self.assertEqual(row.key, f"rebuild/{machine}")
                self.assertEqual(row.running_revision, revision)
                self.assertEqual(snapshot.open_count, for_you.PartialOpenCount(
                    1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))

    def test_stale_comparison_does_not_claim_a_running_revision(self) -> None:
        self.refresh_with_revision_history(
            f"{'87bbeb2' + '0' * 33}\x1f2026-11-21T12:00:00Z\x1fUpdate the editor\x1f")
        answer = rebuild_row.read(self.config, clock=lambda: 10_000_000_000)
        snapshot = for_you.read(self.config, rebuild=answer)
        row, = snapshot.rows
        self.assertEqual(snapshot.open_count, for_you.StaleOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
        self.assertEqual(row.running_revision, "")

    def test_dirty_running_revision_keeps_its_dirty_suffix(self) -> None:
        self.refresh_with_revision_history(
            f"{'87bbeb2' + '0' * 33}\x1f2026-11-21T12:00:00Z\x1fUpdate the editor\x1f", dirty=True)
        row, = self.read().rows
        self.assertEqual(row.running_revision, "03c7c81" + "0" * 33 + "-dirty")

    def test_rebuilds_lists_changes_after_a_dirty_switch(self) -> None:
        self.refresh_with_revision_history(
            f"{'87bbeb2' + '0' * 33}\x1f2026-11-21T12:00:00Z\x1fUpdate the editor\x1f", dirty=True)
        body = change_browser.rebuild_list(rebuild_row.read(self.config), rebuild_row.read_recorded_changes(self.config),
                                           staff.snapshot())
        self.assertIn('<article data-machine="natedev"><h2>Rebuild natedev</h2>', body)
        self.assertIn("<h3>Commits</h3>", body)
        self.assertIn("<dd>Update the editor</dd>", body)

    def test_old_change_cache_cannot_prove_the_running_revision_is_clean(self) -> None:
        self.refresh_with_revision_history("")
        changes = rebuild_row.changes_path(self.cache)
        commit = rebuild_row.Change("87bbeb2" + "0" * 33, "2026-11-21T12:00:00Z", "Update the editor", "")
        _ = changes.write_text(json.dumps({"natedev": {"running_path": "/nix/store/running-linux",
            "running_revision": "03c7c81" + "0" * 33, "configured_revision": "87bbeb2" + "0" * 33,
            "commits": [vars(commit)]}}))
        row, = self.read().rows
        self.assertEqual(row.running_revision, "")
        self.assertEqual(rebuild_row.read_changes(self.config)["natedev"], (commit,))

    def test_global_count_does_not_read_compared_changes(self) -> None:
        self.write_comparison("rebuild natedev")
        need.add_need("mac", "b" * 40, "Apply Mac settings.", "console", "staff-a")
        _ = self.add_action()
        with (patch.dict(os.environ, {"CONF_DIR": str(self.config.parent)}),
              patch.object(rebuild_row, "read_compared_changes", return_value={}) as changes):
            for source, load in (("explicit", lambda: for_you.read_for_status_line(self.config)),
                                 ("default", for_you.read_for_status_line)):
                with self.subTest(source=source):
                    actions = load().status_line_actions()
                    self.assertEqual(actions, for_you.StatusLineActions(1))
            self.assertEqual(for_you.global_action_count(), "3")
            self.assertEqual(for_you_count.global_action_count(self.config), "3")
        changes.assert_not_called()

    def test_mac_console_address_and_statusline_count_use_the_daemon_socket(self) -> None:
        requests: list[str] = []

        class CountServer(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                _ = self.wfile.write(b'{"available":true,"count":3}')

            @override
            def log_message(self, format: str, *args: object) -> None:
                del format, args

        def read_address(command: list[str], **options: object) -> str:
            self.assertEqual(command, ["tailscale", "--socket=/var/run/tailscaled.socket", "ip", "-4", "fixture-console"])
            self.assertEqual(options, {"text": True, "stderr": subprocess.DEVNULL, "timeout": 2})
            return "127.0.0.1\n"

        _ = write_config_fixture(self.root / "console.conf", "for_you.host=fixture-console\n")
        with ThreadingHTTPServer(("127.0.0.1", 0), CountServer) as server:
            port = server.server_port
            _ = write_config_fixture(self.root / "review_links.conf", f"server_port={port}\n")
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with (patch.dict(os.environ, {"REVIEW_LINKS_HOST": ""}), patch.object(sys, "platform", "darwin"),
                      patch.object(subprocess, "check_output", new=read_address)):
                    self.assertEqual(for_you.console_address(), for_you.ConsoleAddress("127.0.0.1", port))
                    self.assertEqual(for_you_count.console_action_count(), "3")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requests, ["/console/for-you.json?view=count"])

    def test_revision_cache_must_match_the_system_and_configuration(self) -> None:
        self.refresh_with_revision_history(f"{'87bbeb2' + '0' * 33}\x1f2026-11-21T12:00:00Z\x1fUpdate the editor\x1f")
        answer = rebuild_row.read(self.config)
        expected = answer.expected
        assert isinstance(expected, rebuild_row.ExpectedSystems)
        for comparison in (
            replace(answer, running_paths={"natedev": "/nix/store/another-system"}),
            replace(answer, expected=replace(expected, commit="b" * 40)),
        ):
            with self.subTest(comparison=comparison):
                row, = for_you.read(self.config, rebuild=comparison).rows
                self.assertEqual(row.running_revision, "")
                self.assertEqual(row.reason, rebuild_row.CHANGES_NOT_READ)

    def test_stale_comparison_never_proves_completion(self) -> None:
        need.add_need("natedev", "c" * 40, "Show the build result.", "console", "staff-a")
        self.write_comparison(due="0")
        snapshot = self.read()
        self.assertEqual(snapshot.rows[0].status, "open")
        self.assertEqual(snapshot.open_count, for_you.StaleOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
        self.assertEqual(snapshot.unavailable, ())

    def test_stale_positive_comparison_preserves_open_signal(self) -> None:
        self.write_comparison("rebuild mac", "0")
        snapshot = self.read()
        self.assertEqual(snapshot.rows[0].status, "open")
        self.assertEqual(snapshot.open_count, for_you.StaleOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))

    def test_missing_or_damaged_comparison_keeps_open_needs_and_marks_the_count(self) -> None:
        need.add_need("natedev", "c" * 40, "Show the build result.", "console", "staff-a")
        self.cache.unlink()
        snapshot = self.read()
        self.assertEqual(snapshot.rows[0].status, "open")
        expected = for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,))
        self.assertEqual(snapshot.open_count, expected)
        self.assertEqual(snapshot.unavailable, ())
        for contents in ("damaged", "\n0\n\n" + "[" * 10_000):
            with self.subTest(size=len(contents)):
                _ = self.cache.write_text(contents)
                damaged = self.read()
                self.assertEqual(damaged.open_count, expected)
                self.assertEqual([row.key for row in damaged.rows], ["rebuild/natedev"])
                self.assertEqual(damaged.unavailable, ())

    def test_failed_needs_read_preserves_actions_and_prevents_false_completion(self) -> None:
        key = self.add_action()
        _ = self.complete_need()
        self.assertEqual(self.read().open_count, for_you.KnownOpenCount(1))
        with patch.object(need, "read_needs", side_effect=OSError("Fixture source failure.")):
            snapshot = self.read()
        rows = {row.key: row for row in snapshot.rows}
        self.assertEqual(rows[key].status, "open")
        self.assertNotIn("rebuild/natedev", rows)
        self.assertEqual(snapshot.open_count, for_you.StaleOpenCount(1, (for_you.ForYouCountPart.REBUILD_REQUESTS,)))
        self.assertIn("rebuild needs", [source.source for source in snapshot.unavailable])

    def test_damaged_history_does_not_hide_open_requests(self) -> None:
        self.store.folder.mkdir()
        _ = (self.store.folder / "bad.json").write_text("{")
        done = need.needs_folder() / "done"
        done.mkdir(parents=True)
        _ = (done / "bad.json").write_text("{}")
        need.add_need("mac", "a" * 40, "Show the build result.", "console", "staff-a")
        snapshot = self.read()
        self.assertEqual({source.source for source in snapshot.unavailable}, {"actions"})
        self.assertEqual([row.key for row in snapshot.rows], ["rebuild/mac"])
        self.assertEqual(snapshot.open_count, for_you.UnavailableOpenCount())

    def test_failed_staff_read_preserves_raw_requester_and_marker(self) -> None:
        _ = self.add_action()
        with patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Fixture staff failure.")):
            snapshot = self.read()
        self.assertEqual(snapshot.rows[0].requested_by, "staff-a")
        self.assertEqual(snapshot.unavailable[0].source, "staff")

    def test_failed_config_preserves_open_need_without_inventing_cwd(self) -> None:
        need.add_need("mac", "a" * 40, "Apply settings.", "console", "staff-a")
        self.config.unlink()
        environment = {**fixture_git_environment(self.root), "GIT_CEILING_DIRECTORIES": str(self.root.parent)}

        def find_checkout(command: list[str], *, capture_output: bool, text: Literal[True],
                          check: bool) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command, ["git", "-C", str(self.root), "rev-parse", "--show-toplevel"])
            return run_fixture_git(command, capture_output=capture_output, text=text, check=check, env=environment)

        with patch.object(subprocess, "run", side_effect=find_checkout):
            snapshot = self.read()
            payload = self.console_payload()
        self.assertEqual(snapshot.rows[0].status, "open")
        self.assertEqual(snapshot.rows[0].cwd, "")
        self.assertEqual(snapshot.open_count, for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
        # The badge shows the number and no state word (morty, Nov 27).
        self.assertEqual((payload["available"], payload.get("count"), payload.get("unavailable")),
                         (True, 1, ["rebuild comparison"]))
        # The panel names the missing configuration; the count stays partial.
        self.assertEqual([(source.source, source.partial) for source in snapshot.unavailable],
                         [("rebuild comparison", False)])

    def test_open_count_counts_each_machine_and_each_action_once(self) -> None:
        _ = self.add_action()
        _ = self.add_action("other")
        need.add_need("mac", "a" * 40, "Apply A.", "console", "staff-a")
        need.add_need("mac", "b" * 40, "Apply B.", "console", "staff-a")
        self.write_comparison("rebuild mac, rebuild natedev")
        self.assertEqual(self.read().open_count, for_you.KnownOpenCount(4))

    def test_failed_comparison_evaluation_cannot_prove_completion(self) -> None:
        need.add_need("natedev", "c" * 40, "Show the build result.", "console", "staff-a")
        answer = rebuild_row.read(self.config)
        failed = replace(answer, failure=rebuild_row.EvaluationFailure("a" * 40, (), 1.0))
        with patch.object(rebuild_row, "read", return_value=failed):
            snapshot = self.read()
        self.assertEqual(snapshot.rows[0].status, "open")

    def test_refresh_without_probe_settings_keeps_the_comparison(self) -> None:
        self.cache.unlink()
        at = 10_000_000_000

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            match command[0]:
                case "git":
                    return "a" * 40 + "\0Update natedev"
                case "nix":
                    return self.nix_path(command, "/nix/store/expected-linux", "/nix/store/expected-mac")
                case "realpath":
                    return "/nix/store/older-linux"
                case "ssh":
                    return "/nix/store/expected-mac"
                case _:
                    self.fail(f"Unexpected command: {command}")

        rebuild_row.write(self.config, run, clock=lambda: at)
        before = rebuild_row.read(self.config)
        self.assertEqual(before.compared, ("natedev",))
        _ = self.config.write_text(self.config.read_text().replace("rebuild.ssh=mac\n", ""))

        def skipped(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            self.fail(f"Unexpected command: {command}")

        rebuild_row.write(self.config, skipped, clock=lambda: at + 100)
        with redirect_stderr(StringIO()) as log:
            payload = self.console_payload()
        self.assertEqual(log.getvalue(), "")
        self.assertIs(payload["available"], True)
        assert payload["available"] is True
        self.assertEqual((payload["count"], payload.get("partial")), (1, None))
        self.assertEqual([entry["key"] for entry in payload["entries"]], ["rebuild/natedev"])
        answer = rebuild_row.read(self.config)
        self.assertEqual(answer.compared, before.compared)
        self.assertEqual(answer.expected, before.expected)
        self.assertEqual(answer.configured_subject, before.configured_subject)
        self.assertEqual(answer.confirmed_systems, before.confirmed_systems)
        self.assertEqual(answer.evaluated_system_paths, before.evaluated_system_paths)
        details = cast(dict[str, object], json.loads(self.cache.read_text().splitlines()[3]))
        self.assertEqual(details["running_system_probes"], {"natedev": None, "mac": None})

    def test_skipped_refresh_uses_the_newest_comparison_on_disk(self) -> None:
        self.assertEqual(self.console_payload().get("count"), 0)
        self.write_comparison("rebuild natedev", "0")
        self.assertEqual(self.console_payload().get("count"), 1)
        _ = self.config.write_text(self.config.read_text().replace("rebuild.ssh=mac\n", ""))

        with patch.object(rebuild_row, "command_output", side_effect=AssertionError("A probe ran.")) as run:
            rebuild_row.write(self.config, run)
        run.assert_not_called()

        answer = rebuild_row.read(self.config)
        self.assertIs(answer.probes.natedev, rebuild_row.RunningProbeOutcome.DID_NOT_RUN)
        self.assertEqual(answer.compared, ("natedev",))
        for _ in range(2):
            payload = self.console_payload()
            self.assertIs(payload["available"], True)
            assert payload["available"] is True
            self.assertEqual(payload["count"], 1)
            self.assertEqual([entry["key"] for entry in payload["entries"]], ["rebuild/natedev"])

    def test_bad_cache_paths_keep_readable_stores_and_log_each_failure_once(self) -> None:
        action = self.add_action()
        need.add_need("mac", "a" * 40, "Apply settings.", "staff-a")
        config = self.config.read_text()
        blocked = self.root / "cache-directory"
        blocked.mkdir()
        invalid_home = "~for-you-missing-fixture-user/cache"
        for path in (invalid_home, invalid_home, str(blocked), str(self.root / "missing-cache")):
            with self.subTest(path=path):
                _ = self.config.write_text(config)
                self.write_comparison("rebuild natedev")
                self.assertEqual(self.console_payload().get("count"), 3)
                _ = self.config.write_text(config.replace(f"rebuild.cache={self.cache}", f"rebuild.cache={path}"))
                with redirect_stderr(StringIO()) as log:
                    for _ in range(2):
                        payload = self.console_payload()
                        self.assertIs(payload["available"], True)
                        assert payload["available"] is True
                        self.assertEqual(payload["count"], 2)
                        self.assertEqual({entry["key"] for entry in payload["entries"]}, {action, "rebuild/mac"})
                    snapshot = self.read()
                    self.assertEqual(snapshot.count_with_current_stores(), for_you.KnownOpenCount(2))
                    _ = for_you.source_paths(self.config)
                lines = log.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn(path, lines[0])

    def test_skipped_refresh_keeps_one_when_the_mac_running_path_is_unknown(self) -> None:
        self.write_comparison("rebuild natedev", "0", running_paths={"natedev": "/nix/store/older-linux"},
                              probes={"natedev": True, "mac": False})
        self.assertEqual(self.console_payload().get("count"), 1)
        _ = self.config.write_text(self.config.read_text().replace("rebuild.ssh=mac\n", ""))
        with patch.object(rebuild_row, "command_output", side_effect=AssertionError("A probe ran.")) as run:
            rebuild_row.write(self.config, run)
        run.assert_not_called()

        payload = self.console_payload()
        self.assertIs(payload["available"], True)
        assert payload["available"] is True
        self.assertEqual(payload["count"], 1)
        self.assertEqual([entry["key"] for entry in payload["entries"]], ["rebuild/natedev"])

    def test_failed_source_read_before_the_probes_logs_nothing(self) -> None:
        self.write_comparison("rebuild natedev", "0",
                              running_paths={"natedev": "/nix/store/older-linux", "mac": "/nix/store/expected-mac"})
        with (redirect_stderr(StringIO()) as log,
              patch.object(rebuild_row.RebuildSettings, "read", side_effect=OSError("Fixture source failure.")),
              patch.object(rebuild_row, "command_output", side_effect=AssertionError("A probe ran.")) as run):
            rebuild_row.write(self.config, run)
            self.assertEqual(self.console_payload().get("count"), 1)
            self.assertEqual(self.console_payload().get("count"), 1)
        run.assert_not_called()
        self.assertEqual(log.getvalue(), "")

    def test_background_refresh_logs_the_failed_probe_to_syslog(self) -> None:
        self.write_comparison("rebuild natedev", "0", running_paths={"natedev": "/nix/store/older-linux"})

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            match command[0]:
                case "git":
                    return "a" * 40
                case "realpath":
                    return "/nix/store/older-linux"
                case "ssh":
                    return ""
                case _:
                    self.fail(f"Unexpected command: {command}")

        with (patch.object(rebuild_row, "command_output", side_effect=run),
              patch.object(rebuild_row, "write_changes"),
              patch("syslog.openlog"), patch("syslog.syslog") as log,
              redirect_stderr(StringIO()) as stderr):
            self.assertEqual(rebuild_row.main(["refresh", "--config", str(self.config)]), 0)
            self.assertEqual(self.console_payload().get("count"), 1)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(log.call_count, 1)
        self.assertEqual(log.call_args.args[-1], "rebuild comparison: mac: The running system probe failed.")

    def test_comparison_counts_every_combination_of_machine_facts(self) -> None:
        facts = tuple(product(rebuild_row.RunningProbeOutcome, ("missing", "match", "mismatch"), (False, True)))
        prior = rebuild_row.read(self.config)
        for natedev, mac in product(facts, repeat=2):
            with self.subTest(natedev=natedev, mac=mac):
                confirmed: dict[str, rebuild_row.ConfirmedRunningSystem] = {}
                expected: dict[str, rebuild_row.EvaluatedSystemPath] = {}
                running: dict[str, str] = {}
                wanted: set[str] = set()
                for machine, (probe, path, has_expected) in zip(rebuild_row.MACHINES, (natedev, mac), strict=True):
                    wanted_path = f"/nix/store/expected-{machine}"
                    if has_expected:
                        expected[machine] = rebuild_row.EvaluatedSystemPath(wanted_path, 2.0, "a" * 40)
                    if path != "missing":
                        observed = wanted_path if path == "match" else f"/nix/store/older-{machine}"
                        confirmed[machine] = rebuild_row.ConfirmedRunningSystem(observed, 1.0)
                        if probe is rebuild_row.RunningProbeOutcome.SUCCEEDED:
                            running[machine] = observed
                    if has_expected and path == "mismatch":
                        wanted.add(machine)
                answer = replace(prior, expected=rebuild_row.NoExpectedSystems(), running_paths=running,
                                 probes=rebuild_row.RunningSystemProbes(natedev[0], mac[0]),
                                 confirmed_systems=confirmed, evaluated_system_paths=expected)
                answer = replace(answer, failure=rebuild_row.EvaluationFailure("a" * 40, (), 2.0))
                snapshot = for_you.read(self.config, rebuild=answer)
                self.assertEqual([row.key for row in snapshot.rows], [f"rebuild/{machine}" for machine in sorted(wanted)])
                count = snapshot.open_count
                self.assertNotIsInstance(count, for_you.UnavailableOpenCount)
                assert not isinstance(count, for_you.UnavailableOpenCount)
                self.assertEqual(count.value, len(wanted))
                self.assertEqual(snapshot.count_with_current_stores(), for_you.KnownOpenCount(len(wanted)))

    def test_failed_mac_evaluation_without_a_saved_path_keeps_the_natedev_count(self) -> None:
        at = 10_000_000_000
        for running_mac, command_error in (("/nix/store/running-mac", False), ("", False), ("", True)):
            with self.subTest(running_mac=running_mac, command_error=command_error):
                self.cache.unlink()
                running_natedev = "/nix/store/older-linux"

                def run(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    match command[0]:
                        case "git":
                            return "a" * 40
                        case "nix":
                            if command_error and "darwinConfigurations." in command[-1]:
                                raise OSError("The Mac evaluation failed.")
                            return self.nix_path(command, "/nix/store/expected-linux", "")
                        case "realpath":
                            return running_natedev
                        case "ssh":
                            if command_error:
                                raise OSError("The Mac probe failed.")
                            return running_mac
                        case _:
                            self.fail(f"Unexpected command: {command}")

                with redirect_stderr(StringIO()) as log:
                    rebuild_row.write(self.config, run, clock=lambda: at)
                    payload = self.console_payload()
                    self.assertEqual(self.console_payload(), payload)
                answer = rebuild_row.read(self.config)
                self.assertNotIn("mac", answer.evaluated_system_paths)
                self.assertEqual(answer.compared, ("natedev",))
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([entry["key"] for entry in payload["entries"]], ["rebuild/natedev"])
                evaluation_failure = "rebuild comparison: mac: The expected system evaluation failed."
                probe_failure = "rebuild comparison: mac: The running system probe failed."
                probe_log = [] if running_mac else [probe_failure]
                cache_failure, *command_failures = log.getvalue().splitlines()
                self.assertTrue(cache_failure.startswith("rebuild cache: "))
                self.assertIn(str(self.cache), cache_failure)
                self.assertEqual(command_failures, [evaluation_failure, *probe_log])

                running_natedev = "/nix/store/expected-linux"
                with redirect_stderr(StringIO()) as retry_log:
                    rebuild_row.write(self.config, run, clock=lambda: at + 100)
                    snapshot = self.read()
                self.assertEqual(retry_log.getvalue().splitlines(), probe_log)
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(0, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.assertEqual(snapshot.rows, ())
                self.assertEqual(snapshot.unavailable, ())

    def test_failed_ssh_comparison_cannot_prove_mac_completion(self) -> None:
        need.add_need("mac", "c" * 40, "Show the build result on the Mac.", "console", "staff-a")
        _ = self.complete_need("natedev")
        self.cache.unlink()

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            if command[0] == "git":
                return "a" * 40
            if command[0] == "nix":
                return self.nix_path(command, "/nix/store/expected-linux", "/nix/store/expected-mac")
            return "/nix/store/expected-linux" if command[0] == "realpath" else ""

        rebuild_row.write(self.config, run, clock=lambda: 9_999_999_900)
        snapshot = self.read()
        rows = {row.key: row for row in snapshot.rows}
        self.assertEqual(rows["rebuild/mac"].status, "open")
        self.assertNotIn("rebuild/natedev", rows)
        self.assertEqual(snapshot.open_count, for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
        self.assertEqual(snapshot.unavailable, ())

    def test_notifier_counts_last_observed_system_only_for_a_failed_probe(self) -> None:
        _ = self.add_action()
        self.write_comparison(probes={"natedev": True, "mac": False})
        cache = rebuild_row.changes_path(self.cache)
        for changes in ("{}", '{"mac": []}'):
            with self.subTest(changes=changes):
                _ = cache.write_text(changes, encoding="utf-8")
                snapshot = self.read()
                payload = self.console_payload()
                self.assertEqual(snapshot.unavailable, ())
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.assertIs(payload["available"], True)
                self.assertEqual((payload.get("count"), payload.get("partial")), (1, True))
        for running_path, probe_succeeded, expected in (
            ("/nix/store/expected-mac", False, (1, True)),
            ("/nix/store/older-mac", False, (2, True)),
            ("/nix/store/older-mac", True, (1, False)),
        ):
            with self.subTest(running_path=running_path, probe_succeeded=probe_succeeded):
                self.write_comparison(probes={"natedev": True, "mac": probe_succeeded})
                change = rebuild_row.ComparedChanges(running_path, "b" * 40, "a" * 40, ())
                _ = cache.write_text(json.dumps({"mac": asdict(change)}), encoding="utf-8")
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("stale", False)), expected)

    def test_failed_probes_keep_the_confirmed_rebuild_until_a_good_probe_clears_it(self) -> None:
        previous = rebuild_row.ComparedChanges("/nix/store/expected-mac", "b" * 40, "a" * 40, ())
        _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({"mac": asdict(previous)}), encoding="utf-8")

        def refresh(at: int, mac_path: str) -> None:
            def run(command: list[str], *, timeout: int = 30) -> str:
                _ = timeout
                if command[0] == "git":
                    return "a" * 40
                if command[0] == "realpath":
                    return "/nix/store/expected-linux"
                return mac_path if command[0] == "ssh" and command[-1] == "realpath /run/current-system" else ""

            rebuild_row.write(self.config, run, clock=lambda: at)
            rebuild_row.write_changes(self.config, run)

        refresh(10_000_000_000, "/nix/store/rollback-mac")
        self.assertEqual(self.console_payload().get("count"), 1)
        refresh(10_000_000_100, "")
        payload = self.console_payload()
        self.assertEqual((payload.get("count"), payload.get("stale")), (1, True))
        self.assertEqual([row.key for row in self.read().rows], ["rebuild/mac"])
        refresh(10_000_000_200, "/nix/store/expected-mac")
        self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})
        earlier_rollback = replace(previous, running_path="/nix/store/rollback-mac")
        _ = rebuild_row.changes_path(self.cache).write_text(
            json.dumps({"mac": asdict(earlier_rollback)}), encoding="utf-8")
        refresh(10_000_000_300, "")
        self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": [], "stale": True,
                                                     "kept_parts": (for_you.ForYouCountPart.REBUILD_COMPARISON,)})

    def test_failed_probe_keeps_a_saved_need_until_that_machine_confirms_a_match(self) -> None:
        at = 10_000_000_000
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                saved_path = "/nix/store/previous-system"
                running_paths = {machine: saved_path}
                self.write_comparison(f"rebuild {machine}", running_paths=running_paths)
                self.assertEqual(self.console_payload().get("count"), 1)
                expected = {"natedev": "/nix/store/expected-linux", "mac": "/nix/store/expected-mac"}
                expected[machine] = saved_path
                failed = True

                def run(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    match command[0]:
                        case "git":
                            return "b" * 40
                        case "nix":
                            return self.nix_path(command, expected["natedev"], expected["mac"])
                        case "realpath" | "ssh":
                            target = "natedev" if command[0] == "realpath" else "mac"
                            return "" if failed and target == machine else expected[target]
                        case _:
                            self.fail(f"Unexpected command: {command}")

                failures: list[str] = []
                rebuild_row.write(self.config, run, clock=lambda: at, report_failure=failures.append)
                answer = rebuild_row.read(self.config)
                self.assertIs(answer.probes.outcome(machine), rebuild_row.RunningProbeOutcome.FAILED)
                self.assertEqual(failures, [f"rebuild comparison: {machine}: The running system probe failed."])
                self.assertEqual(answer.compared, (machine,))
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual(payload["count"], 1)
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{machine}"])

                failed = False
                rebuild_row.write(self.config, run, clock=lambda: at + 100, report_failure=self.fail)
                answer = rebuild_row.read(self.config)
                self.assertIs(answer.probes.outcome(machine), rebuild_row.RunningProbeOutcome.SUCCEEDED)
                self.assertEqual(answer.compared, ())
                self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})

    def test_rebuild_comparison_survives_reader_restart(self) -> None:
        previous = rebuild_row.ComparedChanges("/nix/store/expected-mac", "b" * 40, "a" * 40, ())
        _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({"mac": asdict(previous)}), encoding="utf-8")
        at = 10_000_000_000
        mac_path = "/nix/store/rollback-mac"
        commit = "a" * 40

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            if command[0] == "git":
                return commit
            if command[0] == "realpath":
                return "/nix/store/expected-linux"
            if command[0] == "nix":
                return ""
            self.assertEqual(command[0], "ssh")
            return mac_path

        rebuild_row.write(self.config, run, clock=lambda: at)
        self.assertEqual(self.console_payload().get("count"), 1)
        mac_path = ""
        rebuild_row.write(self.config, run, clock=lambda: at + 100)
        before = self.console_payload()
        self.assertEqual((before.get("count"), before.get("stale")), (1, True))
        for refreshed_at, commit in ((at + 100, "a" * 40), (at + 200, "b" * 40)):
            with self.subTest(refreshed_at=refreshed_at):
                rebuild_row.write(self.config, run, clock=lambda: refreshed_at)
                payload = {**before, "partial": True} if commit == "b" * 40 else before
                self.assertEqual(self.console_payload(), payload)
                answer = rebuild_row.read(self.config)
                self.assertIs(answer.probes.mac, rebuild_row.RunningProbeOutcome.FAILED)
                self.assertNotIn("mac", answer.running_paths)
                self.assertEqual(answer.confirmed_systems["mac"], rebuild_row.ConfirmedRunningSystem(
                    "/nix/store/rollback-mac", at))
                self.assertEqual(answer.evaluated_system_paths["mac"].path, "/nix/store/expected-mac")
                self.assertEqual(answer.confirmed_systems["natedev"].observed_at, refreshed_at)

    def test_a_need_from_the_changes_cache_survives_a_revision_change_until_a_probe_matches(self) -> None:
        at = 10_000_000_000
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                saved_path = "/nix/store/previous-system"
                changes = rebuild_row.ComparedChanges(saved_path, "c" * 40, "a" * 40, ())
                _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({machine: asdict(changes)}))
                self.assertEqual([row.key for row in self.read().rows], [f"rebuild/{machine}"])
                self.assertEqual(self.console_payload().get("count"), 1)

                expected = {"natedev": "/nix/store/expected-linux", "mac": "/nix/store/expected-mac"}
                expected[machine] = saved_path
                reachable = False

                def run(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    match command[0]:
                        case "git":
                            return "b" * 40
                        case "nix":
                            return self.nix_path(command, expected["natedev"], expected["mac"])
                        case "realpath" | "ssh":
                            target = "natedev" if command[0] == "realpath" else "mac"
                            return expected[target] if reachable or target != machine else ""
                        case _:
                            self.fail(f"Unexpected command: {command}")

                failures: list[str] = []
                rebuild_row.write(self.config, run, clock=lambda: at, report_failure=failures.append)
                self.assertEqual(failures, [f"rebuild comparison: {machine}: The running system probe failed."])
                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.configured_revision(), "b" * 40)
                self.assertNotIn(machine, answer.confirmed_systems)
                self.assertEqual(answer.compared, (machine,))
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual(payload["count"], 1)
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{machine}"])

                reachable = True
                rebuild_row.write(self.config, run, clock=lambda: at + 100, report_failure=self.fail)
                self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})

    def test_a_saved_path_cannot_clear_a_need_while_the_probe_fails(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                answer = rebuild_row.read(self.config)
                expected = answer.evaluated_system_paths[machine].path
                path = rebuild_row.changes_path(self.cache)
                changes = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                _ = path.write_text(json.dumps({machine: asdict(changes)}))
                self.assertEqual(self.console_payload().get("count"), 1)
                observations = rebuild_row.observed_need_path(self.cache, machine)
                self.assertIs(cast(object, json.loads(observations.read_text())), True)

                _ = path.write_text(json.dumps({machine: asdict(replace(changes, running_path=expected))}))
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual(payload["count"], 1)
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{machine}"])
                self.assertIs(rebuild_row.read(self.config).probes.outcome(machine), rebuild_row.RunningProbeOutcome.FAILED)

                self.write_comparison()
                self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                self.assertEqual(self.console_payload().get("count"), 0)

    def test_a_skipped_refresh_cannot_interleave_the_read_and_save_of_a_need(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(due="0")
                expected = rebuild_row.read(self.config).running_paths[machine]
                self.write_comparison(due="0", probes={target: target != machine for target in rebuild_row.MACHINES})
                changes = rebuild_row.changes_path(self.cache)
                mismatch = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                _ = changes.write_text(json.dumps({machine: asdict(mismatch)}))
                observation = rebuild_row.observed_need_path(self.cache, machine)
                refreshed = False
                tried_to_publish = False
                read_text = Path.read_text

                def skip_probes(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    self.assertEqual(command[0], "git")
                    return ""

                def publish() -> None:
                    nonlocal refreshed
                    _ = changes.write_text(json.dumps({machine: asdict(replace(mismatch, running_path=expected))}))
                    rebuild_row.write(self.config, skip_probes)
                    refreshed = True

                def read_then_try_to_publish(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                    nonlocal tried_to_publish
                    value = read_text(path, encoding=encoding, errors=errors)
                    if path == changes and not tried_to_publish:
                        tried_to_publish = True
                        with observation.with_suffix(".lock").open("a") as lock:
                            try:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                return value
                        publish()
                    return value

                with patch.object(Path, "read_text", autospec=True, side_effect=read_then_try_to_publish):
                    first_keys = [row.key for row in self.read().rows]
                if not refreshed:
                    publish()
                answer = rebuild_row.read(self.config)
                self.assertTrue(tried_to_publish)
                self.assertIs(answer.probes.outcome(machine), rebuild_row.RunningProbeOutcome.DID_NOT_RUN)
                self.assertEqual(first_keys, [f"rebuild/{machine}"])
                self.assertEqual((answer.compared, observation.exists()), ((machine,), True))

                replace_file = os.replace
                published: list[Path] = []

                def replace_with_lock(source: str | Path, destination: str | Path) -> None:
                    path = Path(destination)
                    if path in (self.cache, changes):
                        with observation.with_suffix(".lock").open("a") as lock:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        published.append(path)
                    replace_file(source, destination)

                def skip_active_probes(command: list[str], *, timeout: int = 30) -> str:
                    _ = command, timeout
                    return ""

                # write_changes skips a file with the same text, so new spacing makes it publish the same list.
                _ = changes.write_text(json.dumps(json.loads(changes.read_text(encoding="utf-8")), indent=1))
                with patch.object(os, "replace", side_effect=replace_with_lock):
                    rebuild_row.write(self.config, skip_probes, clock=lambda: 10_000_000_000)
                    rebuild_row.write_changes(self.config, skip_active_probes)
                self.assertEqual(published, [self.cache, changes])

                self.write_comparison()
                self.assertEqual(self.read().rows, ())
                self.assertFalse(observation.exists())

    def test_the_count_saves_a_need_from_the_same_changes_read(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                answer = rebuild_row.read(self.config)
                expected = answer.evaluated_system_paths[machine].path
                path = rebuild_row.changes_path(self.cache)
                path.unlink(missing_ok=True)
                mismatch = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                reads = 0

                def publish_after_read(cache: Path) -> dict[str, rebuild_row.CachedChanges]:
                    nonlocal reads
                    _ = cache
                    reads += 1
                    if reads == 1:
                        _ = path.write_text(json.dumps({machine: asdict(mismatch)}))
                        return {}
                    return {machine: mismatch}

                with patch.object(rebuild_row, "_read_changes", side_effect=publish_after_read):
                    first_count = self.console_payload().get("count")
                match = json.dumps({machine: asdict(replace(mismatch, running_path=expected))})
                _ = path.write_text(match)
                second_count = self.console_payload().get("count")
                _ = path.write_text(json.dumps({machine: asdict(mismatch)}))
                third_count = self.console_payload().get("count")
                observations = rebuild_row.observed_need_path(self.cache, machine)
                self.assertIs(cast(object, json.loads(observations.read_text())), True)

                _ = path.write_text(match)
                fourth_count = self.console_payload().get("count")
                self.assertEqual((reads, first_count, second_count, third_count, fourth_count), (1, 0, 0, 1, 1))
                self.write_comparison()
                self.assertEqual(self.console_payload().get("count"), 0)

    def test_the_count_includes_a_need_if_the_observation_write_fails(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                mismatch = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({machine: asdict(mismatch)}))
                with patch.object(atomic_file, "atomic_sample", side_effect=OSError("Fixture write failed.")) as save:
                    self.assertEqual(self.console_payload().get("count"), 1)
                save.assert_called_once()
                observations = rebuild_row.observed_need_path(self.cache, machine)
                self.assertFalse(observations.exists())

    def test_the_observed_needs_failures_leave_the_count_from_other_facts(self) -> None:
        action = self.add_action()
        for machine, failure in product(rebuild_row.MACHINES, ("lock", "read", "write")):
            with self.subTest(machine=machine, failure=failure):
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                observations = rebuild_row.observed_need_path(self.cache, machine)
                observations.unlink(missing_ok=True)
                change = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({machine: asdict(change)}))
                with ExitStack() as fixtures, redirect_stderr(StringIO()) as log:
                    match failure:
                        case "lock":
                            _ = fixtures.enter_context(patch.object(rebuild_row, "_observation_lock",
                                                                    side_effect=ValueError("Fixture lock failure.")))
                        case "read":
                            _ = observations.write_text("{}", encoding="utf-8")
                        case "write":
                            _ = fixtures.enter_context(patch.object(atomic_file, "atomic_sample",
                                                                    side_effect=ValueError("Fixture write failure.")))
                    snapshot = self.read()
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(2, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.assertEqual(snapshot.unavailable, ())
                self.assertEqual({row.key for row in snapshot.rows}, {action, f"rebuild/{machine}"})
                self.assertIn("rebuild observed needs:", log.getvalue())

    def test_a_damaged_observed_need_keeps_the_other_machines_need(self) -> None:
        for machine, other in (("mac", "natedev"), ("natedev", "mac")):
            with self.subTest(machine=machine):
                for target in rebuild_row.MACHINES:
                    rebuild_row.observed_need_path(self.cache, target).unlink(missing_ok=True)
                self.write_comparison(probes=dict.fromkeys(rebuild_row.MACHINES, False))
                mismatch = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                changes = rebuild_row.changes_path(self.cache)
                _ = changes.write_text(json.dumps({target: asdict(mismatch) for target in rebuild_row.MACHINES}))
                self.assertEqual([row.key for row in self.read().rows], ["rebuild/mac", "rebuild/natedev"])
                changes.unlink()

                observations = rebuild_row.observed_need_path(self.cache, machine)
                _ = observations.write_text(json.dumps(machine + "x"), encoding="utf-8")
                with redirect_stderr(StringIO()) as log:
                    snapshot = self.read()
                    answer = rebuild_row.read(self.config)
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.assertEqual([row.key for row in snapshot.rows], [f"rebuild/{other}"])
                self.assertIn(f"{self.cache}: {machine}:", log.getvalue())
                self.assertNotIn(f"{self.cache}: {other}:", log.getvalue())
                self.assertEqual(answer.unavailable_observed_needs, {machine})

    def test_refresh_publishes_a_mismatch_when_its_observed_need_is_unreadable(self) -> None:
        at = 10_000_000_000
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                observations = rebuild_row.observed_need_path(self.cache, machine)
                for target in rebuild_row.MACHINES:
                    rebuild_row.observed_need_path(self.cache, target).unlink(missing_ok=True)
                self.write_comparison(due="0")
                expected = rebuild_row.read(self.config).running_paths
                self.assertEqual(self.read().open_count, for_you.StaleOpenCount(
                    0, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                _ = observations.write_text("{", encoding="utf-8")
                other = "mac" if machine == "natedev" else "natedev"
                other_observation = rebuild_row.observed_need_path(self.cache, other)
                _ = other_observation.write_text("true", encoding="utf-8")
                published = [f"rebuild {machine}", str(at + 60)]
                read_text = Path.read_text

                def read_published(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                    if path in (observations, other_observation):
                        self.assertEqual(self.cache.read_bytes().decode().splitlines()[:2], published)
                    return read_text(path, encoding=encoding, errors=errors)

                def run(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    match command[0]:
                        case "git":
                            return "a" * 40
                        case "realpath" | "ssh":
                            target = "natedev" if command[0] == "realpath" else "mac"
                            return "/nix/store/mismatch" if target == machine else expected[target]
                        case _:
                            self.fail(f"Unexpected command: {command}")

                failures: list[str] = []
                with patch.object(Path, "read_text", autospec=True, side_effect=read_published):
                    rebuild_row.write(self.config, run, clock=lambda: at, report_failure=failures.append)
                self.assertEqual(self.cache.read_text().splitlines()[:2], published)
                self.assertFalse(other_observation.exists())
                self.assertEqual(len(failures), 1)
                self.assertIn(f"{self.cache}: {machine}:", failures[0])
                with redirect_stderr(StringIO()):
                    snapshot = self.read()
                self.assertEqual([row.key for row in snapshot.rows], [f"rebuild/{machine}"])

    def test_a_cache_path_from_an_older_revision_cannot_clear_a_saved_need(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                other = "mac" if machine == "natedev" else "natedev"
                self.write_comparison(f"rebuild {machine}")
                self.assertEqual(self.console_payload().get("count"), 1)
                original = rebuild_row.read(self.config)
                lines = self.cache.read_text().splitlines()
                details = cast(dict[str, dict[str, object]], json.loads(lines[3]))
                older_path = rebuild_row.EvaluatedSystemPath(original.running_paths[machine], 1.0, "b" * 40)
                details["evaluated_system_paths"][machine] = older_path.details()
                _ = self.cache.write_text("\n".join((*lines[:3], json.dumps(details))) + "\n")

                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.compared, (machine,))
                self.assertEqual(answer.current_expected_path(machine), "")
                self.assertIs(rebuild_row.machine_rebuild_need(answer, machine).evidence,
                              rebuild_row.ComparisonEvidence.UNKNOWN)
                self.assertIs(rebuild_row.machine_rebuild_need(answer, other).evidence,
                              rebuild_row.ComparisonEvidence.CURRENT)
                self.assertTrue(answer.refresh_due)
                snapshot = self.read()
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.assertEqual([row.key for row in snapshot.rows], [f"rebuild/{machine}"])

                at = 10_000_000_000
                reachable = False
                paths = {target: path.path for target, path in original.evaluated_system_paths.items()}

                def run(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    match command[0]:
                        case "git":
                            return original.configured_revision()
                        case "nix":
                            return self.nix_path(command, paths["natedev"], paths["mac"])
                        case "realpath" | "ssh":
                            target = "natedev" if command[0] == "realpath" else "mac"
                            return paths[target] if reachable or target != machine else ""
                        case _:
                            self.fail(f"Unexpected command: {command}")

                failures: list[str] = []
                rebuild_row.write(self.config, run, clock=lambda: at, report_failure=failures.append)
                self.assertEqual(failures, [f"rebuild comparison: {machine}: The running system probe failed."])
                self.assertEqual(self.console_payload().get("count"), 1)
                reachable = True
                rebuild_row.write(self.config, run, clock=lambda: at + 100, report_failure=self.fail)
                self.assertEqual(self.console_payload().get("count"), 0)

    def test_a_misspelled_need_verb_keeps_the_other_machines_comparison(self) -> None:
        for machine, both_need in product(rebuild_row.MACHINES, (False, True)):
            with self.subTest(machine=machine, both_need=both_need):
                other = "mac" if machine == "natedev" else "natedev"
                machines = rebuild_row.MACHINES if both_need else (machine,)
                self.write_comparison(rebuild_row.rebuild_names(machines))
                original = rebuild_row.read(self.config)
                lines = self.cache.read_text().splitlines()
                lines[0] = lines[0].replace(f"rebuild {machine}", f"rebuid {machine}")
                _ = self.cache.write_text("\n".join(lines) + "\n")

                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.unreadable_comparisons, {machine})
                self.assertEqual(answer.evaluated_system_paths, {other: original.evaluated_system_paths[other]})
                self.assertEqual(answer.running_paths, {other: original.running_paths[other]})
                self.assertEqual(answer.compared, (other,) if both_need else ())
                self.assertTrue(answer.refresh_due)
                payload = self.console_payload()
                self.assertEqual((payload.get("count"), payload.get("partial")), (int(both_need), True))

    def test_a_bad_need_marker_keeps_the_other_machines_comparison(self) -> None:
        for machine, both_need in product(rebuild_row.MACHINES, (False, True)):
            with self.subTest(machine=machine, both_need=both_need):
                valid = "mac" if machine == "natedev" else "natedev"
                machines = rebuild_row.MACHINES if both_need else (machine,)
                self.write_comparison(rebuild_row.rebuild_names(machines))
                self.assertEqual(self.console_payload().get("count"), len(machines))
                lines = self.cache.read_text().splitlines()
                marker = f"rebuild {machine}"
                lines[0] = lines[0].replace(marker, marker + " extra")
                _ = self.cache.write_text("\n".join(lines) + "\n")
                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.compared, (valid,) if both_need else ())
                self.assertEqual(set(answer.evaluated_system_paths), {valid})
                self.assertEqual(set(answer.confirmed_systems), {valid})
                self.assertTrue(answer.refresh_due)
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (int(both_need), True))
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{valid}"] if both_need else [])

    def test_a_need_marker_with_two_machine_names_only_affects_the_second_word(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                other = "mac" if machine == "natedev" else "natedev"
                self.write_comparison(rebuild_row.rebuild_names(rebuild_row.MACHINES))
                self.assertEqual(self.console_payload().get("count"), 2)
                lines = self.cache.read_text().splitlines()
                marker = f"rebuild {machine}"
                lines[0] = lines[0].replace(marker, f"{marker} {other}")
                _ = self.cache.write_text("\n".join(lines) + "\n")

                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.unreadable_comparisons, {machine})
                self.assertEqual(answer.compared, (other,))
                self.assertTrue(answer.refresh_due)
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{other}"])

    def test_a_need_marker_with_an_unknown_second_word_is_logged_and_ignored(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(rebuild_row.rebuild_names(rebuild_row.MACHINES))
                original = rebuild_row.read(self.config)
                lines = self.cache.read_text().splitlines()
                marker = f"rebuild {machine}{machine[-1]} {machine}"
                lines[0] = lines[0].replace(f"rebuild {machine}", marker)
                _ = self.cache.write_text("\n".join(lines) + "\n")

                with redirect_stderr(StringIO()) as log:
                    answer = rebuild_row.read(self.config)
                self.assertEqual(answer, original)
                self.assertEqual(log.getvalue().splitlines(),
                                 [f"rebuild cache: {self.cache}: Unknown machine in need marker {marker!r}."])

    def test_a_recovered_probe_cannot_clear_a_need_during_a_new_evaluation_failure(self) -> None:
        at = 10_000_000_000
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                self.write_comparison(probes={target: target != machine for target in rebuild_row.MACHINES})
                answer = rebuild_row.read(self.config)
                expected = {target: path.path for target, path in answer.evaluated_system_paths.items()}
                changes = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({machine: asdict(changes)}))
                self.assertEqual(self.console_payload().get("count"), 1)

                evaluation_failed = True

                def run(command: list[str], *, timeout: int = 30) -> str:
                    _ = timeout
                    match command[0]:
                        case "git":
                            return "c" * 40
                        case "nix":
                            paths = {target: "" if evaluation_failed and target == machine else path
                                     for target, path in expected.items()}
                            return self.nix_path(command, paths["natedev"], paths["mac"])
                        case "realpath" | "ssh":
                            return expected["natedev" if command[0] == "realpath" else "mac"]
                        case _:
                            self.fail(f"Unexpected command: {command}")

                failures: list[str] = []
                rebuild_row.write(self.config, run, clock=lambda: at, report_failure=failures.append)
                answer = rebuild_row.read(self.config)
                self.assertEqual(failures, [f"rebuild comparison: {machine}: The expected system evaluation failed."])
                self.assertEqual(answer.configured_revision(), "c" * 40)
                self.assertTrue(answer.probes.succeeded(machine))
                self.assertEqual(answer.evaluated_system_paths[machine].revision, "a" * 40)
                self.assertEqual(self.console_payload().get("count"), 1)
                self.assertEqual([row.key for row in self.read().rows], [f"rebuild/{machine}"])

                evaluation_failed = False
                rebuild_row.write(self.config, run, clock=lambda: at + 700, report_failure=self.fail)
                self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})

    def test_a_damaged_changes_record_keeps_the_other_machines_saved_path(self) -> None:
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                valid = "mac" if machine == "natedev" else "natedev"
                self.write_comparison(probes={"natedev": False, "mac": False})
                changes = rebuild_row.ComparedChanges("/nix/store/older", "b" * 40, "a" * 40, ())
                damaged = {**asdict(changes), "commits": "bad"}
                _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({machine: damaged, valid: asdict(changes)}))
                snapshot = self.read()
                self.assertEqual([row.key for row in snapshot.rows], [f"rebuild/{valid}"])
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(1, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.write_comparison()
                self.assertEqual(self.console_payload().get("count"), 0)

    def test_a_damaged_machine_record_keeps_the_other_machines_comparison(self) -> None:
        fields = ("running_system_probes", "confirmed_running_systems", "evaluated_system_paths")
        for invalid, field, needed in product(rebuild_row.MACHINES, fields, (False, True)):
            with self.subTest(machine=invalid, field=field, needed=needed):
                valid = "mac" if invalid == "natedev" else "natedev"
                machines = rebuild_row.MACHINES if needed else (valid,)
                self.write_comparison(rebuild_row.rebuild_names(machines))
                lines = self.cache.read_text().splitlines()
                original = rebuild_row.read(self.config)
                self.assertEqual(self.console_payload().get("count"), len(machines))
                details = cast(dict[str, dict[str, object]], json.loads(lines[3]))
                if field == "running_system_probes":
                    details[field][invalid] = "bad"
                else:
                    corrupt = cast(dict[str, object], details[field][invalid])
                    corrupt["path"] = "bad"
                _ = self.cache.write_text("\n".join((*lines[:3], json.dumps(details))) + "\n")

                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.compared, (valid,))
                self.assertEqual(answer.configured_revision(), original.configured_revision())
                self.assertTrue(answer.refresh_due)
                self.assertEqual(answer.running_paths, {valid: original.running_paths[valid]})
                self.assertEqual(answer.confirmed_systems, {valid: original.confirmed_systems[valid]})
                self.assertEqual(answer.evaluated_system_paths, {valid: original.evaluated_system_paths[valid]})
                self.assertEqual(answer.probes.outcome(invalid), rebuild_row.RunningProbeOutcome.DID_NOT_RUN)
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{valid}"])

    def test_failed_evaluation_cannot_clear_a_saved_need_with_an_older_expected_path(self) -> None:
        at = 10_000_000_000
        commit = "a" * 40
        local = "/nix/store/expected-linux"
        old_mac = "/nix/store/expected-mac"
        new_mac = "/nix/store/new-mac"
        running_mac = "/nix/store/older-mac"
        evaluated_mac = old_mac

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            match command[0]:
                case "git":
                    return commit
                case "nix":
                    return self.nix_path(command, local, evaluated_mac)
                case "realpath":
                    return local
                case "ssh":
                    return running_mac
                case _:
                    self.fail(f"Unexpected command: {command}")

        self.cache.unlink()
        rebuild_row.write(self.config, run, clock=lambda: at)
        self.assertEqual(self.console_payload().get("count"), 1)

        commit = "b" * 40
        running_mac = old_mac
        evaluated_mac = ""
        failures: list[str] = []
        rebuild_row.write(self.config, run, clock=lambda: at + 100, report_failure=failures.append)
        answer = rebuild_row.read(self.config)
        self.assertEqual(answer.configured_revision(), commit)
        self.assertEqual(answer.evaluated_system_paths["mac"], rebuild_row.EvaluatedSystemPath(old_mac, at, "a" * 40))
        self.assertEqual(answer.running_paths["mac"], old_mac)
        self.assertEqual(failures, ["rebuild comparison: mac: The expected system evaluation failed."])
        payload = self.console_payload()
        self.assertEqual((answer.compared, payload.get("count"), payload.get("partial")), (("mac",), 1, True))
        self.assertIs(payload["available"], True)
        assert payload["available"] is True
        self.assertEqual([entry["key"] for entry in payload["entries"]], ["rebuild/mac"])

        evaluated_mac = running_mac = new_mac
        rebuild_row.write(self.config, run, clock=lambda: at + 700, report_failure=self.fail)
        self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})

    def test_natedev_comparison_updates_during_a_failed_mac_evaluation(self) -> None:
        self.cache.unlink()
        at = 10_000_000_000
        commit = "a" * 40
        expected_natedev = running_natedev = "/nix/store/expected-linux"
        expected_mac = running_mac = "/nix/store/expected-mac"
        evaluations = 0

        def run(command: list[str], *, timeout: int = 30) -> str:
            nonlocal evaluations
            _ = timeout
            match command[0]:
                case "git":
                    return commit
                case "nix":
                    evaluations += 1
                    return self.nix_path(command, expected_natedev, expected_mac)
                case "realpath":
                    return running_natedev
                case _:
                    self.assertEqual(command[0], "ssh")
                    return running_mac

        rebuild_row.write(self.config, run, clock=lambda: at)
        self.assertEqual(self.console_payload().get("count"), 0)
        commit = "b" * 40
        expected_natedev = "/nix/store/next-linux"
        expected_mac = running_mac = ""
        for elapsed, count in ((100, 1), (200, 0)):
            with self.subTest(elapsed=elapsed):
                rebuild_row.write(self.config, run, clock=lambda: at + elapsed)
                payload = self.console_payload()
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("stale")), (count, True))
                self.assertEqual([row["key"] for row in payload["entries"]], ["rebuild/natedev"] if count else [])
                self.assertEqual(self.console_payload(), payload)
                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.evaluated_system_paths, {
                    "natedev": rebuild_row.EvaluatedSystemPath(expected_natedev, at + 100, "b" * 40),
                    "mac": rebuild_row.EvaluatedSystemPath("/nix/store/expected-mac", at, "a" * 40),
                })
                self.assertEqual(answer.confirmed_systems, {
                    "natedev": rebuild_row.ConfirmedRunningSystem(running_natedev, at + elapsed),
                    "mac": rebuild_row.ConfirmedRunningSystem("/nix/store/expected-mac", at),
                })
            running_natedev = expected_natedev
        self.assertEqual(evaluations, 4)

    def test_mac_nix_abort_does_not_prevent_a_natedev_evaluation(self) -> None:
        self.cache.unlink()
        at = 10_000_000_000
        commit = "a" * 40
        running_natedev = expected_natedev = "/nix/store/expected-linux"
        mac = "/nix/store/expected-mac"
        running_mac = mac
        mac_aborts = False
        evaluations: list[str] = []

        def run(command: list[str], *, timeout: int = 30) -> str:
            match command[0]:
                case "git":
                    return commit
                case "realpath":
                    return running_natedev
                case "ssh":
                    return running_mac
                case "nix":
                    self.assertEqual(timeout, 120)
                    expression = command[-1]
                    self.assertIn(f"?rev={commit}", expression)
                    local = "nixosConfigurations." in expression
                    remote = "darwinConfigurations." in expression
                    if remote and mac_aborts:
                        result = subprocess.CompletedProcess(command, 1, "", "error: evaluation aborted")
                        with patch.object(subprocess, "run", return_value=result):
                            output = rebuild_row.command_output(command, timeout=timeout)
                    elif local and remote:
                        output = json.dumps({"natedev": expected_natedev, "mac": mac})
                    else:
                        output = json.dumps(expected_natedev if local else mac)
                    evaluations.append("both" if local and remote else "natedev" if local else "mac")
                    return output
                case _:
                    self.fail(f"Unexpected command: {command}")

        rebuild_row.write(self.config, run, clock=lambda: at)
        self.assertEqual(self.console_payload().get("count"), 0)
        evaluations.clear()
        commit = "b" * 40
        expected_natedev = "/nix/store/next-linux"
        mac_aborts = True
        running_mac = "/nix/store/another-mac"
        rebuild_row.write(self.config, run, clock=lambda: at + 100)
        payload = self.console_payload()
        self.assertEqual((payload.get("count"), payload.get("partial")), (1, True))
        self.assertEqual(evaluations, ["natedev", "mac"])
        paths = rebuild_row.read(self.config).evaluated_system_paths
        self.assertEqual(paths["natedev"], rebuild_row.EvaluatedSystemPath(expected_natedev, at + 100, "b" * 40))
        self.assertEqual(paths["mac"], rebuild_row.EvaluatedSystemPath(mac, at, "a" * 40))

        running_natedev = expected_natedev
        rebuild_row.write(self.config, run, clock=lambda: at + 200)
        self.assertEqual(self.console_payload().get("count"), 0)
        self.assertEqual(evaluations, ["natedev", "mac"])

        mac_aborts = False
        running_mac = mac
        rebuild_row.write(self.config, run, clock=lambda: at + 700)
        self.assertEqual(evaluations, ["natedev", "mac", "mac"])
        self.assertEqual(rebuild_row.read(self.config).evaluated_system_paths["natedev"], paths["natedev"])
        self.assertEqual(self.console_payload(), {"available": True, "count": 0, "entries": []})

    def test_notifier_keeps_count_when_staff_is_unreadable_or_the_comparison_expires(self) -> None:
        _ = self.add_action()
        self.write_comparison("rebuild mac")
        self.assertEqual(self.console_payload().get("count"), 2)
        with patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Fixture staff failure.")):
            failed = self.console_payload()
            self.assertEqual(failed.get("count"), 2)
            self.assertEqual((failed.get("stale"), failed.get("partial"), failed.get("kept_parts")),
                             (True, True, (for_you.ForYouCountPart.STAFF,)))
        self.write_comparison("rebuild mac", "0")
        payload = self.console_payload()
        self.assertEqual((payload.get("count"), payload.get("stale")), (2, True))

    def test_expired_comparison_has_a_stale_count_type(self) -> None:
        self.write_comparison(due="0")
        count = self.read().open_count
        kept = (for_you.ForYouCountPart.REBUILD_COMPARISON,)
        self.assertEqual(count, for_you.StaleOpenCount(0, kept))
        payload = self.console_payload()
        self.assertEqual(payload, {"available": True, "count": 0, "entries": [], "stale": True, "kept_parts": kept})

    def test_failed_probe_compares_the_retained_path_with_the_new_expected_path(self) -> None:
        self.write_comparison(running_paths={"mac": "/nix/store/expected-mac"})
        original = rebuild_row.read(self.config)
        self.assertEqual(self.console_payload().get("count"), 0)
        expected = original.expected
        assert isinstance(expected, rebuild_row.ExpectedSystems)
        next_mac = "/nix/store/new-mac"
        changed = replace(original, expected=replace(expected, mac=next_mac),
                          probes=rebuild_row.RunningSystemProbes(natedev=True), running_paths={},
                          evaluated_system_paths={**original.evaluated_system_paths,
                                                  "mac": rebuild_row.EvaluatedSystemPath(next_mac, 2.0, expected.commit)})
        old = rebuild_row.ComparedChanges(expected.mac, "b" * 40, "a" * 40, ())
        _ = rebuild_row.changes_path(self.cache).write_text(json.dumps({"mac": asdict(old)}), encoding="utf-8")
        with patch.object(rebuild_row, "read", return_value=changed):
            payload = self.console_payload()
        self.assertEqual((payload.get("count"), payload.get("stale")), (1, True))
        _ = self.cache.write_text("damaged", encoding="utf-8")
        payload = self.console_payload()
        self.assertEqual((payload.get("count"), payload.get("partial")), (0, True))

    def test_failed_action_read_keeps_its_part_of_the_count(self) -> None:
        _ = self.add_action()
        _ = self.add_action("release")
        self.write_comparison("rebuild mac", running_paths={"mac": "/nix/store/older-mac"})
        self.assertEqual(self.console_payload().get("count"), 3)
        with patch.object(ActionStore, "list", side_effect=OSError("The action store is unreadable.")):
            payload = self.console_payload()
            self.assertEqual((payload.get("count"), payload.get("stale")), (3, True))
            self.assertEqual(payload.get("kept_parts"), (for_you.ForYouCountPart.ACTIONS,))
            self.assertEqual(self.read().open_count, for_you.StaleOpenCount(3, (for_you.ForYouCountPart.ACTIONS,)))
            self.write_comparison()
            self.assertEqual(self.console_payload().get("count"), 2)
        self.assertEqual(self.console_payload().get("count"), 2)

    def test_kept_rebuild_requests_and_current_comparison_count_each_machine_once(self) -> None:
        _ = self.add_action()
        need.add_need("mac", "a" * 40, "Apply settings.", "staff-a")
        self.assertEqual(self.read().open_count, for_you.KnownOpenCount(2))
        with patch.object(need, "read_needs", side_effect=OSError("The requests are unreadable.")):
            self.write_comparison("rebuild mac, rebuild natedev")
            snapshot = self.read()
            self.assertEqual(snapshot.open_count,
                             for_you.StaleOpenCount(3, (for_you.ForYouCountPart.REBUILD_REQUESTS,)))
            mac = next(row for row in snapshot.rows if row.key == "rebuild/mac")
            self.assertEqual([request.reason for request in mac.requests], ["Apply settings."])
            self.write_comparison("rebuild mac, rebuild natedev", due="0")
            self.assertEqual(self.read().open_count, for_you.StaleOpenCount(
                3, (for_you.ForYouCountPart.REBUILD_REQUESTS, for_you.ForYouCountPart.REBUILD_COMPARISON)))

    def test_rebuild_cwd_uses_the_selected_machine_config(self) -> None:
        self.write_comparison("rebuild mac, rebuild natedev")
        rows = {row.key: row for row in self.read().rows}
        self.assertEqual(rows["rebuild/mac"].cwd, "/fixture/mac/nixos")
        self.assertEqual(rows["rebuild/natedev"].cwd, str(self.root / "nixos"))

    def test_waits_includes_staff_name_and_current_phase(self) -> None:
        run = self.root / "alice-run"
        run.mkdir()
        _ = (run / "progress_history_state.json").write_text(
            json.dumps({"open_phases": [{"id": "restore-access", "status": "active"}]}))
        member = staff.StaffRow(staff.StaffId("staff-a"), "unit", "Alice", staff.StaffRoot(),
                                current_session=staff.StaffId("session-a"), run=staff.OpenRun(run))
        need.add_need("mac", "a" * 40, "Apply settings.", "staff-a", "staff-a")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))):
            row = self.read().rows[0]
        self.assertEqual(row.waits, "Alice: restore-access")

    def test_waits_marks_missing_staff_and_missing_current_work(self) -> None:
        need.add_need("mac", "a" * 40, "Apply settings A.", "staff-a", "staff-a")
        need.add_need("mac", "b" * 40, "Apply settings B.", "staff-missing", "staff-a")
        waits = self.read().rows[0].waits
        self.assertIn("Alice: Not recorded", waits)
        self.assertIn("staff-missing: Not recorded", waits)

    def test_legacy_cache_is_unknown_and_the_readable_stores_still_count(self) -> None:
        action = self.add_action()
        need.add_need("natedev", "a" * 40, "Apply settings.", "staff-a")
        self.write_comparison("rebuild mac")
        lines = self.cache.read_text().splitlines()
        details = cast(dict[str, object], json.loads(lines[3]))
        evaluations = cast(dict[str, dict[str, object]], details["evaluated_system_paths"])
        old_evaluations = {machine: {key: value for key, value in fields.items() if key != "revision"}
                           for machine, fields in evaluations.items()}
        for old_cache in (
            "",
            json.dumps({key: value for key, value in details.items() if key != "running_system_probes"}),
            json.dumps({key: value for key, value in details.items() if key != "confirmed_running_systems"}),
            json.dumps({**details, "evaluated_system_paths": old_evaluations}),
        ):
            with self.subTest(cache=old_cache):
                _ = self.cache.write_text("\n".join((*lines[:3], old_cache)) + "\n")
                answer = rebuild_row.read(self.config)
                self.assertEqual(answer.compared, ())
                self.assertTrue(answer.refresh_due)
                snapshot = self.read()
                self.assertEqual({row.key for row in snapshot.rows}, {action, "rebuild/natedev"})
                self.assertEqual(snapshot.open_count,
                                 for_you.PartialOpenCount(2, (for_you.ForYouCountPart.REBUILD_COMPARISON,)))
                self.assertEqual(snapshot.unavailable, ())

        def run(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            match command[0]:
                case "git":
                    return "a" * 40
                case "nix":
                    return self.nix_path(command, "/nix/store/expected-linux", "/nix/store/expected-mac")
                case "realpath":
                    return "/nix/store/expected-linux"
                case "ssh":
                    return "/nix/store/expected-mac"
                case _:
                    self.fail(f"Unexpected command: {command}")

        rebuild_row.write(self.config, run, clock=lambda: 10_000_000_000)
        self.assertEqual(self.read().open_count, for_you.KnownOpenCount(2))


if __name__ == "__main__":
    _ = unittest.main()

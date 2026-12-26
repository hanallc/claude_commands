"""An observed refusal outranks saved room until its own recovery is observed."""
from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override



from scripts.accounts.home_test_support import scratch_account_home
from scripts.accounts import accounts, refusals
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.whoami import usage_store


WEEKLY_REFUSAL_WINDOW = refusals.KnownWindow("weekly")
UNKNOWN_REFUSAL_RESET = refusals.NoResetKnown()


class AccountRefusalTests(unittest.TestCase):
    now: datetime = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
    home: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(scratch_account_home(self.home, {}, clear=True)))
        _ = write_config_fixture(conf.path("showrunners"), "threshold_percent=2\n")

    def refusal(self, *, window: refusals.KnownWindow | refusals.UnknownWindow = WEEKLY_REFUSAL_WINDOW,
                reset: refusals.KnownReset | refusals.NoResetKnown = UNKNOWN_REFUSAL_RESET,
                login: str = "owner@example.invalid", tool: str = "claude") -> refusals.AccountRefusal:
        self.assertIn(tool, ("claude", "codex"))
        return refusals.AccountRefusal("codex" if tool == "codex" else "claude", login, window, reset, self.now)

    def reading(self, *, at: datetime, weekly: float = 80, five: float = 80,
                reset: datetime, tool: str = "claude", include_five: bool = True, fable: float | None = None
                ) -> accounts.FreshReading | accounts.StaleReading | accounts.NoReading:
        usage = usage_store.StoredUsage(weekly=usage_store.StoredWindow(left=weekly,
            resets=reset.isoformat(), at=at.isoformat()))
        if include_five:
            usage["five_hour"] = usage_store.StoredWindow(left=five, resets=reset.isoformat(), at=at.isoformat())
        if fable is not None:
            usage["weekly_fable"] = usage_store.StoredWindow(left=fable, resets=reset.isoformat(), at=at.isoformat())
        file = usage_store.store_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        _ = file.write_text(json.dumps({usage_store.key(tool.capitalize(), "owner@example.invalid"): usage}))
        return refusals.stored_reading("codex" if tool == "codex" else "claude", "owner@example.invalid", self.now + timedelta(minutes=2))

    def test_refusal_round_trips_semantic_window_reset_and_timestamp(self) -> None:
        original = self.refusal(reset=refusals.KnownReset(self.now + timedelta(hours=3)))
        refusals.write_refusal(original)
        self.assertEqual(refusals.load(), {refusals.key("claude", original.login): original})
        self.assertEqual(refusals.store_file(), self.home / ".local/state/accounts/refusals.json")

    def test_refusal_unknown_window_and_reset_round_trip_without_bare_optionals(self) -> None:
        original = self.refusal(window=refusals.UnknownWindow())
        refusals.write_refusal(original)
        self.assertEqual(next(iter(refusals.load().values())), original)

    def test_refusal_store_keys_same_login_independently_for_each_tool(self) -> None:
        claude = self.refusal(login="OWNER@example.invalid")
        codex = self.refusal(tool="codex")
        refusals.write_refusal(claude)
        refusals.write_refusal(codex)
        self.assertEqual(len(refusals.load()), 2)
        self.assertEqual(refusals.load()[refusals.key("claude", "owner@example.invalid")], claude)
        self.assertEqual(refusals.load()[refusals.key("codex", "OWNER@example.invalid")], codex)

    def test_concurrent_refusals_preserve_each_accounts_record_under_the_lock(self) -> None:
        records = [self.refusal(login=f"account-{number}@example.invalid") for number in range(12)]
        with ThreadPoolExecutor(max_workers=4) as workers:
            _ = list(workers.map(refusals.write_refusal, records))
        self.assertEqual(set(refusals.load()), {refusals.key(item.tool, item.login) for item in records})

    def test_known_reset_resolves_at_its_reset_without_a_new_reading(self) -> None:
        reset = self.now + timedelta(minutes=15)
        refused = self.refusal(reset=refusals.KnownReset(reset))
        self.assertFalse(refusals.resolved(refused, accounts.NoReading(), reset - timedelta(microseconds=1)))
        self.assertTrue(refusals.resolved(refused, accounts.NoReading(), reset))

    def test_known_window_resolves_only_above_the_low_quota_percent_for_every_reading_reset(self) -> None:
        reset = self.now + timedelta(hours=3)
        for tool in ("claude", "codex"):
            for name in ("weekly", "five_hour"):
                refused = self.refusal(tool=tool, window=refusals.KnownWindow(name), reset=refusals.KnownReset(reset))
                for reading_reset in (reset, reset + timedelta(days=7), self.now + timedelta(hours=1)):
                    for left, expected in ((100, True), (3, True), (2, False), (1, False), (0, False)):
                        with self.subTest(tool=tool, window=name, reset=reading_reset, left=left):
                            reading = self.reading(at=self.now + timedelta(seconds=1), reset=reading_reset, tool=tool,
                                                   weekly=left if name == "weekly" else 0,
                                                   five=left if name == "five_hour" else 0)
                            self.assertEqual(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)), expected)

    def test_unknown_window_resolves_only_when_each_window_is_above_the_low_quota_percent(self) -> None:
        refused = self.refusal(window=refusals.UnknownWindow())
        for weekly, five, expected in ((80, 0, False), (80, 2, False), (2, 80, False), (3, 3, True),
                                       (2, None, False), (3, None, True)):
            with self.subTest(weekly=weekly, five=five):
                reading = self.reading(at=self.now + timedelta(seconds=1), reset=self.now + timedelta(hours=3),
                                       weekly=weekly, five=five or 0, include_five=five is not None)
                self.assertEqual(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)), expected)

    def test_fable_refusal_resolves_only_with_a_later_fable_reading_above_the_low_quota_percent(self) -> None:
        reset = self.now + timedelta(days=1)
        for window in (WEEKLY_REFUSAL_WINDOW, refusals.FableWeeklyWindow()):
            fable = refusals.AccountRefusal("claude", "owner@example.invalid", window, refusals.KnownReset(reset),
                                            self.now, refusals.FABLE_FAMILY)
            for weekly, left, seconds, expected in ((39, 100, 1, True), (0, 3, 1, True), (100, 2, 1, False),
                                                    (100, 0, 1, False), (100, None, 1, False), (100, 100, 0, False)):
                with self.subTest(window=window, weekly=weekly, left=left, seconds=seconds):
                    reading = self.reading(at=self.now + timedelta(seconds=seconds), weekly=weekly, fable=left, reset=reset)
                    self.assertEqual(refusals.resolved(fable, reading, self.now + timedelta(minutes=2)), expected)

    def test_family_refusal_without_its_own_good_reading_resolves_at_its_reset(self) -> None:
        reset = self.now + timedelta(days=1)
        reading = self.reading(at=self.now + timedelta(seconds=1), weekly=100, reset=self.now + timedelta(days=4))
        opus_reading = self.reading(at=self.now + timedelta(seconds=1), weekly=100, fable=100, reset=self.now + timedelta(days=4))
        for family, value in ((refusals.FABLE_FAMILY, reading), (refusals.ModelFamily("opus"), opus_reading)):
            with self.subTest(family=family):
                refused = refusals.AccountRefusal("claude", "owner@example.invalid", WEEKLY_REFUSAL_WINDOW,
                                                  refusals.KnownReset(reset), self.now, family)
                self.assertFalse(refusals.resolved(refused, value, reset - timedelta(microseconds=1)))
                self.assertTrue(refusals.resolved(refused, value, reset))
                unknown_reset = replace(refused, reset=refusals.NoResetKnown())
                week_end = self.now + timedelta(days=7)
                self.assertFalse(refusals.resolved(unknown_reset, value, week_end - timedelta(microseconds=1)))
                self.assertTrue(refusals.resolved(unknown_reset, value, week_end))

    def test_positive_reading_before_refusal_never_resolves_it(self) -> None:
        reset = self.now + timedelta(hours=3)
        refused = self.refusal(reset=refusals.KnownReset(reset))
        reading = self.reading(at=self.now - timedelta(seconds=1), reset=reset + timedelta(days=7))
        self.assertFalse(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)))

    def test_reading_at_same_time_as_refusal_never_resolves_it(self) -> None:
        refused = self.refusal(window=refusals.UnknownWindow())
        reading = self.reading(at=self.now, reset=self.now + timedelta(days=7))
        self.assertFalse(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)))

    def test_known_weekly_refusal_needs_only_its_own_window_to_recover(self) -> None:
        refused = self.refusal(window=refusals.KnownWindow("weekly"))
        reading = self.reading(at=self.now + timedelta(seconds=1), reset=self.now + timedelta(hours=3), five=0)
        self.assertTrue(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)))
        reading = self.reading(at=self.now + timedelta(seconds=1), reset=self.now + timedelta(hours=3), five=1)
        self.assertTrue(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)))

    def test_stale_or_missing_reading_does_not_resolve_an_unexpired_refusal(self) -> None:
        refused = self.refusal(reset=refusals.KnownReset(self.now + timedelta(hours=3)))
        full = accounts.ReadingWindow(100, refusals.NoResetKnown(), self.now + timedelta(seconds=1))
        for reading in (accounts.NoReading(), accounts.StaleReading(), accounts.StaleReading(full, full)):
            with self.subTest(reading=reading):
                self.assertFalse(refusals.resolved(refused, reading, self.now))

    def test_unknown_refusal_window_requires_new_readings_even_when_a_reset_was_recorded(self) -> None:
        refused = self.refusal(window=refusals.UnknownWindow(), reset=refusals.KnownReset(self.now))
        self.assertFalse(refusals.resolved(refused, accounts.NoReading(), self.now))

    def test_weekly_refusal_does_not_resolve_when_only_five_hour_reset_moves_later(self) -> None:
        reset = self.now + timedelta(hours=3)
        refused = self.refusal(reset=refusals.KnownReset(reset))
        at = self.now + timedelta(seconds=1)
        reading = accounts.FreshReading(
            accounts.ReadingWindow(0, refusals.KnownReset(reset), at),
            accounts.ReadingWindow(80, refusals.KnownReset(reset + timedelta(hours=5)), at), "0")
        self.assertFalse(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)))

    def test_reading_with_only_one_window_observed_after_refusal_does_not_resolve_unknown_window(self) -> None:
        refused = self.refusal(window=refusals.UnknownWindow())
        reset = refusals.KnownReset(self.now + timedelta(hours=3))
        reading = accounts.FreshReading(accounts.ReadingWindow(80, reset, self.now + timedelta(seconds=1)),
            accounts.ReadingWindow(80, reset, self.now - timedelta(seconds=1)), "0")
        self.assertFalse(refusals.resolved(refused, reading, self.now + timedelta(minutes=2)))

    def test_family_and_all_model_refusals_on_one_account_both_survive_and_old_records_load(self) -> None:
        reset = refusals.KnownReset(self.now + timedelta(days=1))
        everything = self.refusal(reset=reset)
        fable = refusals.AccountRefusal("claude", "owner@example.invalid", WEEKLY_REFUSAL_WINDOW, reset,
                                        self.now - timedelta(hours=1), refusals.ModelFamily("fable"))
        refusals.write_refusal(fable)
        refusals.write_refusal(everything)
        refusals.write_refusal(replace(fable, at=self.now - timedelta(hours=2)))
        self.assertEqual(refusals.load(), {refusals.key("claude", "owner@example.invalid"): everything,
                                           refusals.refusal_key(fable): fable})
        stored = cast(dict[str, dict[str, str]], json.loads(refusals.store_file().read_text()))
        # The old reader needs these five text fields; it reads the family record as a weekly refusal.
        self.assertEqual(stored[refusals.refusal_key(fable)], {"tool": "claude", "login": "owner@example.invalid",
            "window": "weekly", "reset": reset.at.isoformat(), "at": fable.at.isoformat(), "family": "fable"})
        old = {"tool": "claude", "login": "owner@example.invalid", "window": "unknown", "reset": "", "at": self.now.isoformat()}
        _ = refusals.store_file().write_text(json.dumps({"claude:owner@example.invalid": old}))
        self.assertEqual(refusals.load(), {refusals.key("claude", "owner@example.invalid"): refusals.AccountRefusal(
            "claude", "owner@example.invalid", refusals.UnknownWindow(), refusals.NoResetKnown(), self.now, refusals.ALL_MODELS)})

    def test_blocking_honors_a_family_refusal_only_for_its_family_or_an_unknown_family(self) -> None:
        fable = refusals.AccountRefusal("claude", "owner@example.invalid", WEEKLY_REFUSAL_WINDOW,
            refusals.KnownReset(self.now + timedelta(days=1)), self.now, refusals.ModelFamily("fable"))
        held = {refusals.refusal_key(fable): fable}
        for family, expected in ((refusals.ModelFamily("fable"), fable), (refusals.ModelFamily("opus"), None),
                                 (refusals.UNKNOWN_FAMILY, fable)):
            with self.subTest(family=family):
                self.assertEqual(refusals.blocking(held, "claude", "OWNER@example.invalid", family,
                                                   accounts.NoReading(), self.now), expected)

    def test_model_family_names_claude_model_ids_and_aliases(self) -> None:
        families = frozenset({"fable", "opus", "sonnet", "haiku"})
        for model, expected in (("claude-fable-5-2", refusals.ModelFamily("fable")),
                                ("claude-opus-5-5", refusals.ModelFamily("opus")),
                                ("claude-opus-5-5[1m]", refusals.ModelFamily("opus")),
                                ("claude-3-5-sonnet-20241022", refusals.ModelFamily("sonnet")),
                                ("haiku", refusals.ModelFamily("haiku")),
                                ("opusplan", refusals.UNKNOWN_FAMILY), ("default", refusals.UNKNOWN_FAMILY),
                                ("claude-cowork-1-0", refusals.UNKNOWN_FAMILY),
                                ("<synthetic>", refusals.UNKNOWN_FAMILY), ("", refusals.UNKNOWN_FAMILY)):
            with self.subTest(model=model):
                self.assertEqual(refusals.model_family(model, families), expected)

    def test_claude_families_are_the_registry_family_keys(self) -> None:
        self.assertEqual(refusals.claude_families(), frozenset())
        registry = conf.path("models")
        _ = registry.write_text("[claude.families]\nfable=fable\nOpus=opus\n\n[roles]\nproducer=claude:fable:high\n")
        self.assertEqual(refusals.claude_families(), frozenset({"fable", "opus"}))
        self.assertEqual(refusals.model_family("claude-sonnet-5-5", refusals.claude_families()), refusals.UNKNOWN_FAMILY)

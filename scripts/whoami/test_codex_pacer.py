"""The pacer's plan, its measurements, and the rollout reader feeding them."""

import json
import os
import sys
from copy import deepcopy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from collections.abc import Iterator, Mapping
from pathlib import Path
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lib import models_registry
from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from typing import cast, override
from unittest.mock import patch


from scripts.whoami import codex_pacer as pacer
from scripts.whoami import note_file


class FakeNote:
    def __init__(self, tool: str, fields: dict[str, str]) -> None:
        self.tool: str = tool
        self.fields: dict[str, str] = fields

    def get(self, key: str) -> str | None:
        return self.fields.get(key)


NOW = datetime(2026, 10, 1, 17, 0, tzinfo=timezone.utc)


def local(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).astimezone().replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")


class RegistryPacerTests(ScriptRepositoryTestCase):
    def test_worker_default_is_recorded_with_a_different_tier_for_one_pass(self) -> None:
        registry = self.repo / "config/models.conf"
        cli = self.repo / "config/cli.conf"
        native = self.home / ".codex/config.toml"
        native.parent.mkdir()
        self.environment.update(CONF_DIR=str(registry.parent), MODELS_CONFIG_FILE=str(registry),
                                CODEX_CONFIG_FILE=str(native))
        for key in models_registry.OPERATION_ENVIRONMENT:
            _ = self.environment.pop(key, None)
        tick = """
import json, sys
from contextlib import nullcontext
from datetime import datetime
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from scripts.whoami import codex_pacer as pacer
with patch.object(pacer, "slot_tier", return_value="fast") if sys.argv[3] == "pace" else nullcontext():
    plan = pacer.tick([], datetime.fromisoformat(sys.argv[2]))
print(json.dumps((plan, pacer.describe(plan), pacer.load_state()["history"])))
"""
        for stored_tier, native_tier, launch_tier in (("fast", "default", "fast"), ("", "fast", ""),
                                                    ("pace", "default", "fast")):
            with self.subTest(registry_tier=stored_tier or "inherit"):
                cli.unlink(missing_ok=True)
                _ = write_registry(registry, {"producer_defaults": {"model": "claude:opus:high"},
                    "direct.options": {"codex_service_tier": stored_tier or None, "codex_service_tier.impl": "flex"}})
                _ = native.write_text(f'service_tier = "{native_tier}"\n')
                state = self.root / (stored_tier or "inherit")
                self.environment.update(CODEX_PACER_STATE_DIR=str(state), CODEX_PACER_TIER_FILE=str(state / "tier"))
                _ = self.git("add", "-A", "config")
                _ = self.git("commit", "-qm", "legacy pacer settings")
                with (patch.dict(os.environ, self.environment, clear=True),
                      patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                      patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
                    migration = models_registry.preview_role_migration(self.repo)
                for index in range(4):
                    if index == 2:
                        _ = registry.write_text(migration.after.models)
                        _ = cli.write_text(migration.after.cli)
                    with self.subTest(approved=index >= 2, restart=index % 2 == 1):
                        now = NOW + timedelta(hours=index)
                        result = self.run_in_repo(sys.executable, "-c", tick, str(Path(__file__).resolve().parents[2]),
                                                  now.isoformat(), stored_tier)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        plan, status, history = cast(tuple[pacer.Plan, list[str], list[list[str]]],
                                                    json.loads(result.stdout))
                        self.assertEqual(plan["registry_tier"], stored_tier)
                        if stored_tier == "pace":
                            self.assertEqual(status[0], "Tier now: fast")
                        else:
                            self.assertIn(f"registry tier is {stored_tier or 'inherit'}", status[0])
                        self.assertEqual(history, [[NOW.isoformat(timespec="seconds"), "fast"]])
                        with patch.dict(os.environ, self.environment, clear=True):
                            configuration = models_registry.launch_snapshot()
                            override = models_registry.worker_launch_settings("impl", configuration=configuration)
                            inherited = models_registry.worker_launch_settings("test", configuration=configuration)
                        self.assertEqual(override.service_tier, "flex")
                        self.assertEqual(inherited.service_tier, launch_tier)


class PlanTests(unittest.TestCase):
    def test_registry_tier_reads_only_the_installed_registry(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = root / "models.conf"
        (root / "cli.conf").mkdir()
        legacy = "[direct.options]\ncodex_service_tier=flex\n[role_service_tiers]\nworker=fast\n"
        _ = registry.write_text(legacy)
        inherited = models_registry.LaunchModelConfiguration(
            registry, "[direct.options]\ncodex_service_tier=default\n", ())
        with (patch.dict(os.environ, inherited.environment({"CONF_DIR": str(root)}), clear=True),
              patch.object(models_registry, "launch_snapshot", side_effect=AssertionError("read the registry only")),
              patch.object(models_registry, "registry_text", wraps=models_registry.registry_text) as read):
            self.assertEqual(pacer.registry_tier(), "flex")
            read.assert_called_once_with()

    def test_registry_tier_follows_the_current_config_directory(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ):
            _ = os.environ.pop("MODELS_CONFIG_FILE", None)
            for tier in ("default", "fast"):
                config = root / tier
                config.mkdir()
                _ = (config / "models.conf").write_text(f"[direct.options]\ncodex_service_tier={tier}\n")
                os.environ["CONF_DIR"] = str(config)
                self.assertEqual(pacer.registry_tier(), tier)

    def test_share_spends_exactly_the_affordable_rate(self) -> None:
        share = pacer.fast_share(affordable=2.0, demand_rate=1.0, k=3.0)
        self.assertAlmostEqual(1.0 * (1 + share * (3.0 - 1)), 2.0)

    def test_no_fast_when_default_alone_outspends(self) -> None:
        self.assertEqual(pacer.fast_share(affordable=1.0, demand_rate=1.5, k=2.3), 0.0)
        self.assertEqual(pacer.fast_share(affordable=None, demand_rate=1.0, k=2.3), 0.0)
        self.assertEqual(pacer.fast_share(affordable=5.0, demand_rate=0.0, k=2.3), 0.0)

    def test_share_is_capped_at_all_fast(self) -> None:
        self.assertEqual(pacer.fast_share(affordable=10.0, demand_rate=1.0, k=2.0), 1.0)

    def test_fast_takes_the_front_of_each_half_hour(self) -> None:
        start = NOW.replace(minute=30)
        self.assertEqual(pacer.slot_tier(0.5, start + timedelta(minutes=14)), "fast")
        self.assertEqual(pacer.slot_tier(0.5, start + timedelta(minutes=16)), "default")
        self.assertEqual(pacer.slot_tier(0.0, start), "default")

    def test_checkpoints_count_resets_refreshes_and_buffers(self) -> None:
        notes = [
            FakeNote("codex", {"weekly_remaining_usage": "77", "resets": local(164),
                               "limit_reset_count": "2", "limit_reset": "2026-10-22T16:55:26-04:00"}),
            FakeNote("codex", {"weekly_remaining_usage": "0", "resets": local(140), "limit_reset_count": "0"}),
            FakeNote("claude", {"weekly_remaining_usage": "90", "resets": local(10)}),
        ]
        points = pacer.checkpoints(pacer.accounts(notes, NOW), NOW)
        self.assertEqual([round(p["hours"]) for p in points], [140, 164])
        # 77 + 2 limit resets, less the buffer; the second also has the first refresh,
        # less the leftover the first account loses when it resets.
        self.assertEqual([p["budget"] for p in points], [272.0, 367.0])

    def test_a_closed_window_has_refreshed(self) -> None:
        notes = [FakeNote("codex", {"weekly_remaining_usage": "null", "resets": local(-2)})]
        self.assertEqual(pacer.accounts(notes, NOW), [pacer.Account(100.0, note_file.NoResetKnown(), 0)])

    def test_a_lapsed_limit_reset_is_not_counted(self) -> None:
        notes = [FakeNote("codex", {"weekly_remaining_usage": "50", "resets": local(5),
                                    "limit_reset_count": "1", "limit_reset": "2026-09-30T10:00:00-04:00"})]
        self.assertEqual(pacer.accounts(notes, NOW)[0].limit_resets, 0)

    def test_invalid_reset_remains_distinct_from_a_missing_reset_in_accounts(self) -> None:
        missing, invalid = pacer.accounts([
            FakeNote("codex", {"weekly_remaining_usage": "25"}),
            FakeNote("codex", {"weekly_remaining_usage": "25", "resets": "after lunch"}),
        ], NOW)
        self.assertEqual(invalid.resets, note_file.InvalidReset("after lunch"))
        self.assertIsInstance(missing.resets, note_file.NoResetKnown)
        self.assertNotEqual(invalid.resets, missing.resets)
        self.assertEqual(pacer.checkpoints([missing, invalid], NOW), [])


def rollout_line(kind: str, at: datetime, payload: Mapping[str, object]) -> str:
    return json.dumps({"timestamp": at.isoformat(), "type": kind, "payload": payload})


class MeasurementTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def rollout(self, name: str, lines: list[str], tail: str = "") -> Path:
        path = self.root / name
        _ = path.write_text("\n".join(lines) + "\n" + tail, encoding="utf-8")
        return path

    def test_rollout_order_uses_filenames_without_comparing_paths(self) -> None:
        sessions = self.root / "sessions"
        today = NOW.astimezone()
        expected: list[Path] = []
        for back in (1, 0):
            folder = sessions / (today - timedelta(days=back)).strftime("%Y/%m/%d")
            folder.mkdir(parents=True)
            for name in ("rollout-z.jsonl", "rollout-a-2.jsonl", "rollout-a.jsonl"):
                _ = (folder / name).write_text("")
            expected.extend(folder / name for name in ("rollout-a-2.jsonl", "rollout-a.jsonl", "rollout-z.jsonl"))
        with (patch.object(pacer, "SESSIONS", sessions),
              patch.object(Path, "__lt__", side_effect=AssertionError("compared complete paths"))):
            self.assertEqual(list(pacer.rollout_files(NOW, 1)), expected)

    def test_tick_discovers_rollouts_once_and_keeps_the_reused_plan_and_state(self) -> None:
        sessions = self.root / "sessions"
        folder = sessions / NOW.astimezone().strftime("%Y/%m/%d")
        folder.mkdir(parents=True)
        path = folder / "rollout-current.jsonl"
        tokens = rollout_line("token_usage_record", NOW,
                              {"usage": {"input_tokens": 1000, "output_tokens": 0}}) + "\n"
        _ = path.write_text(tokens)
        stale = self.root / "rollout-stale.jsonl"
        state = pacer.empty_state()
        state["files"][str(stale)] = {"offset": 50, "tier": "default", "model": "old"}
        with (patch.object(pacer, "SESSIONS", sessions),
              patch.object(pacer, "STATE_FILE", self.root / "state.json"),
              patch.object(pacer, "PLAN_FILE", self.root / "plan.json"),
              patch.object(pacer, "TIER_FILE", self.root / "tier"),
              patch.object(pacer, "registry_tier", return_value="pace"),
              patch.object(pacer, "rollout_files", wraps=pacer.rollout_files) as discover):
            pacer.write_atomic(pacer.STATE_FILE, json.dumps(state))
            first_plan = pacer.tick([], NOW)
            first_state = pacer.load_state()
            before = {p: p.read_bytes() for p in (pacer.STATE_FILE, pacer.PLAN_FILE, pacer.TIER_FILE)}
            original_open = Path.open
            with patch.object(Path, "open", autospec=True, side_effect=original_open) as opened:
                self.assertEqual(pacer.tick([], NOW), first_plan)
            self.assertEqual(pacer.load_state(), first_state)
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            self.assertNotIn(str(stale), first_state["files"])
            self.assertEqual(first_state["files"][str(path)]["offset"], path.stat().st_size)
            self.assertEqual(first_state["buckets"][pacer.hour_key(NOW)]["tokens"], {"default ?": 1000})
            self.assertFalse(any(call.args[0] == path for call in opened.call_args_list))
            self.assertEqual(discover.call_count, 2)
            # New files and appended tokens are still read on the next tick.
            _ = path.write_text(tokens * 2)
            added = folder / "rollout-new.jsonl"
            _ = added.write_text(tokens)
            _ = pacer.tick([], NOW)
            updated = pacer.load_state()
            self.assertEqual(updated["buckets"][pacer.hour_key(NOW)]["tokens"], {"default ?": 3000})
            self.assertEqual(updated["files"][str(path)]["offset"], path.stat().st_size)
            self.assertEqual(updated["files"][str(added)]["offset"], added.stat().st_size)

    def test_tick_forgets_deleted_rollout_before_reading_its_replacement(self) -> None:
        sessions = self.root / "sessions"
        folder = sessions / NOW.astimezone().strftime("%Y/%m/%d")
        folder.mkdir(parents=True)
        path = folder / "rollout-current.jsonl"
        tokens = rollout_line("token_usage_record", NOW,
                              {"usage": {"input_tokens": 1000, "output_tokens": 0}}) + "\n"
        _ = path.write_text(tokens)
        ingest = pacer.ingest

        def ingest_then_delete(state: pacer.State, files: Iterator[Path]) -> None:
            ingest(state, files)
            path.unlink()

        with (patch.object(pacer, "SESSIONS", sessions),
              patch.object(pacer, "STATE_FILE", self.root / "state.json"),
              patch.object(pacer, "PLAN_FILE", self.root / "plan.json"),
              patch.object(pacer, "TIER_FILE", self.root / "tier"),
              patch.object(pacer, "registry_tier", return_value="pace")):
            with patch.object(pacer, "ingest", side_effect=ingest_then_delete):
                _ = pacer.tick([], NOW)
            deleted = pacer.load_state()
            _ = path.write_text(tokens * 2)
            _ = pacer.tick([], NOW)
            updated = pacer.load_state()
            self.assertEqual(updated["buckets"][pacer.hour_key(NOW)]["tokens"], {"default ?": 3000})
            self.assertNotIn(str(path), deleted["files"])
            self.assertEqual(updated["files"][str(path)]["offset"], path.stat().st_size)

    def test_tokens_take_the_tier_in_force_at_thread_start(self) -> None:
        state = pacer.empty_state()
        state["history"] = [[(NOW - timedelta(hours=2)).isoformat(), "fast"], [(NOW - timedelta(hours=1)).isoformat(), "default"]]
        usage = {"usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 0}}
        early = self.rollout("a.jsonl", [
            rollout_line("session_meta", NOW, {"timestamp": (NOW - timedelta(minutes=90)).isoformat()}),
            rollout_line("turn_context", NOW, {"model": "gpt-test"}),
            rollout_line("token_usage_record", NOW, usage),
        ])
        late = self.rollout("b.jsonl", [
            rollout_line("session_meta", NOW, {"timestamp": (NOW - timedelta(minutes=30)).isoformat()}),
            rollout_line("turn_context", NOW, {"model": "gpt-test"}),
            rollout_line("token_usage_record", NOW, usage),
        ], tail='{"timestamp": "partial')
        pacer.ingest(state, iter([early, late]))
        tokens = state["buckets"][pacer.hour_key(NOW)]["tokens"]
        self.assertEqual(tokens, {"fast gpt-test": 1000.0, "default gpt-test": 1000.0})
        # The unfinished last line waits for the next pass.
        self.assertEqual(state["files"][str(late)]["offset"], late.stat().st_size - len('{"timestamp": "partial'))
        archived = [compressed_copy(path) for path in (early, late)]
        before = deepcopy(state)
        pacer.ingest(state, iter(archived))
        self.assertEqual(state, before)
        fresh = pacer.empty_state()
        fresh["history"] = state["history"]
        pacer.ingest(fresh, iter(archived))
        self.assertEqual(fresh["buckets"], state["buckets"])

    def test_spend_ignores_account_switches_and_limit_resets(self) -> None:
        def reading(minutes: int, used: float, window: int) -> str:
            limits = {"limit_id": "codex", "primary": {"used_percent": used, "resets_at": window}}
            return rollout_line("event_msg", NOW + timedelta(minutes=minutes), {"type": "token_count", "rate_limits": limits})

        week = 1_800_000_000
        path = self.rollout("c.jsonl", [
            reading(0, 10, week), reading(1, 10.5, week), reading(2, 12, week),
            reading(3, 60, week + 999_999),        # another account: a new window, no spend
            reading(4, 0, week), reading(5, 1, week),  # a limit reset, then spend again
            reading(6, 40, week),                  # an impossible jump is not spend
        ])
        config = self.root / "config"
        with patch.dict(os.environ, {"CONF_DIR": str(config)}):
            for max_step_percent, spent in ((3.0, 3.0), (1.0, 1.5)):
                with self.subTest(max_step_percent=max_step_percent):
                    _ = write_config_fixture(config / "codex_pacer.conf", f"sampling.max_step_percent={max_step_percent}\n")
                    state = pacer.empty_state()
                    pacer.ingest(state, iter([path]))
                    self.assertEqual(state["buckets"][pacer.hour_key(NOW)]["spent"], spent)

    def test_fit_recovers_the_fast_premium(self) -> None:
        state = pacer.empty_state()
        for hour in range(60):
            default = 1e6 * (1 + hour % 3)
            fast = 1e6 * (hour % 4)
            state["buckets"][pacer.hour_key(NOW - timedelta(hours=hour))] = {
                "spent": 0.1e-6 * default + 0.25e-6 * fast,
                "tokens": {"default gpt-test": default, "fast gpt-test": fast},
            }
        costs = pacer.fit(state, NOW)
        self.assertAlmostEqual(costs.k, 2.5)
        self.assertEqual(costs.model, "gpt-test")
        # Spend less its fast premium is every token priced at default.
        windows = pacer.demand(state, costs.k, NOW)
        self.assertAlmostEqual(windows["24h"], sum(0.1 * (1 + h % 3 + h % 4) for h in range(24)) / 24)


if __name__ == "__main__":
    _ = unittest.main()

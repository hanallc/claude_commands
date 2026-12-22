"""Check native worker reuse and model settings across assignment retries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from unittest.mock import patch

from scripts.agents import codex_test_support as codex_fixture
from scripts.direct import assign_launcher_test_support as launcher_fixture
from scripts.direct import pass_record
from scripts.direct.assign_launcher_test_support import read_object
from scripts.lib.test_models_registry import write_registry
from scripts.herdr import herdr, worker_panes
from scripts.production import hold_registry, staff

setUpModule = codex_fixture.setUpModule


class AssignReuseTests(launcher_fixture.FirstDispatchFixture):
    def test_model_override_accepts_a_model_from_the_refreshed_catalog(self) -> None:
        model = "gpt-9-sol"
        _ = write_registry(self.registry, {"roles": {"worker.implement": f"codex:{model}:high"}}, update=True)
        self.assertNotIn(f"{model}=high", self.registry.read_text())
        config = self.home / "codex.toml"
        cache = self.home / "models.json"
        _ = config.write_text(f'model = "{model}"\n')
        _ = cache.write_text(json.dumps({"models": [
            {"slug": slug, "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]}
            for slug in ("gpt-test", "gpt-kept-sol", model)
        ]}))
        now = datetime.now(timezone.utc)
        hold = hold_registry.Hold("fixture", "claude", "Pause Claude workers.", self.prompt,
                                  now.date(), now, now + timedelta(hours=1))
        with (patch.dict(os.environ, {
            "CODEX_CONFIG_FILE": str(config),
            "CODEX_MODELS_CACHE_FILE": str(cache),
            "CODEX_CATALOG_SYNC_STATE_FILE": str(self.home / "sync-state"),
            "MODELS_CONFIG_PUBLISH": "0",
            "MODELS_CONFIG_TIER_ONLY": "0",
        }), patch.object(hold_registry, "in_force", return_value=(hold,))):
            _ = self.successful("implement", "--model", f"{model}:high")
        self.assertIn(f"{model}=high", self.registry.read_text())
        command = self.native.fixture.world.requests[-1][1]
        self.assertEqual(command[command.index("--model") + 1], model)

    def test_identical_assign_calls_deliver_two_passes(self) -> None:
        self.first_assignment()
        _ = self.successful()

        self.assertEqual(self.turn_starts, 2)
        first, second = (line for _, line in self.native.agent.submitted)
        self.assertEqual(pass_record.assignment_delivery_prompt(first), pass_record.assignment_delivery_prompt(second))
        first_pass, second_pass = (event["pass_instance_id"] for event in self.events()
                                   if event.get("event_type") == "pass_started")
        self.assertNotEqual(first_pass, second_pass)
        self.assertIn(f"DONE {first_pass}\n", first)
        self.assertIn(f"DONE {second_pass}\n", second)

    def test_a_stopped_native_worker_recovers_the_same_thread_for_named_dispatch(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        row = staff.by_id(staff.StaffId(str(original["staff_id"])))
        assert row is not None
        world = self.native.fixture.world
        source_pane = self.native.agent.submitted[-1][0]
        world.add(row, source_pane, family="codex", live=False)
        _ = self.successful("implement", "--to", name)
        self.assertEqual(self.assignment_records()[name], original)
        self.assertEqual(self.turn_starts, 2)
        self.assertEqual(len(world.locations), 1)
        destination = world.launches[-1]
        self.assertEqual(destination, herdr.ExistingPane(source_pane, "terminal-" + source_pane))
        self.assertNotIn(source_pane, world.locations)
        self.assertEqual(self.native.agent.submitted[-1][0], source_pane)
        self.assertEqual(world.closed, [(source_pane, "terminal-" + source_pane)] * 2)

    def test_a_closed_worker_dispatches_again_on_its_recorded_thread(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        self.assertIsInstance(worker_panes.close(self.native.fixture.parent.id, staff.WorkerName.parse(name)),
                              worker_panes.Closed)
        self.assertEqual(self.assignment_records()[name], original)
        _ = self.successful("implement", "--to", name)
        self.assertEqual(self.assignment_records()[name], original)
        self.assertEqual(self.turn_starts, 2)
        self.assertEqual(len(self.native.fixture.world.locations), 1)

    def test_a_model_override_resumes_a_stopped_worker_on_the_same_thread(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        row = staff.by_id(staff.StaffId(str(original["staff_id"])))
        assert row is not None
        world = self.native.fixture.world
        pane = self.native.agent.submitted[-1][0]
        world.add(row, pane, family="codex", live=False)
        _ = self.successful("implement", "--to", name, "--model", "gpt-other-sol:max")
        command = world.requests[-1][1]
        self.assertEqual(command[command.index("--model") + 1], "gpt-other-sol")
        self.assertIn('model_reasoning_effort="max"', command)
        self.assertEqual(world.launches[-1], herdr.ExistingPane(pane, "terminal-" + pane))
        self.assertEqual(self.assignment_records()[name], original)

    def test_an_unproved_native_worker_receives_no_replacement_or_assignment(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        world = self.native.fixture.world
        opened = worker_panes.start_or_resume(self.native.fixture.parent.id, staff.WorkerName.parse(name), "impl")
        self.assertIsInstance(opened, worker_panes.OpenWorker)
        assert isinstance(opened, worker_panes.OpenWorker)
        world.unknown[opened.pane] = "native process evidence unavailable"
        launches = list(world.launches)
        result = self.launch("implement", "--to", name)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("native process evidence unavailable", (self.session_dir / f"phases/7/{name}_agent.log").read_text())
        self.assertEqual(self.assignment_records()[name], original)
        self.assertEqual(world.launches, launches)
        self.assertEqual(self.turn_starts, 1)

    def test_named_dispatch_reuses_a_thread_and_advances_the_manifest_number(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        _ = self.successful("test", "--to", name)
        self.assertEqual(self.assignment_records()[name], original)
        self.assertEqual(self.turn_starts, 2)
        self.assertEqual(read_object(self.session_dir / "phases/7/dispatch_2_paths.json")["worker"], name)

    def assert_configured_notice(self, name: str, count: int) -> None:
        messages = [line for path in (self.session_dir / "phases/7").glob(f"{name}_agent*.log")
                    for line in path.read_text().splitlines() if line.startswith(f"{name}: configured ")]
        expected = (f"{name}: configured codex1, gpt-kept-sol, high. "
                    + "Use /set_model, then restart to change the model or effort.")
        self.assertEqual(messages, [expected] * count)

    def test_explicit_turn_settings_reuse_the_named_worker_without_rewriting_its_identity(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        for count, options in enumerate((["--model", "gpt-other-sol:high"], ["--effort", "max"]), 1):
            with self.subTest(options=options):
                _ = self.successful("implement", "--to", name, *options)
                command = self.native.fixture.world.requests[-1][1]
                self.assertEqual(command[command.index("--model") + 1], "gpt-kept-sol")
                self.assertIn('model_reasoning_effort="high"', command)
                self.assertEqual(self.assignment_records()[name], original)
                self.assert_configured_notice(name, count)
        self.assertEqual(self.turn_starts, 3)

    def test_a_model_override_reuses_an_idle_worker_with_the_configured_settings(self) -> None:
        self.first_assignment()
        name, before = next(iter(self.assignment_records().items()))
        _ = self.successful("implement", "--model", "gpt-other-sol:high")
        self.assertEqual(self.assignment_records(), {name: before})
        command = self.native.fixture.world.requests[-1][1]
        self.assertEqual(command[command.index("--model") + 1], "gpt-kept-sol")
        self.assertIn('model_reasoning_effort="high"', command)
        self.assert_configured_notice(name, 1)
        self.assertEqual(self.turn_starts, 2)

    def test_a_saved_identity_model_is_history_while_the_turn_uses_the_registry(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        identity_path = self.session_dir / f"impl_worker_{name}.json"
        _ = identity_path.write_text('{"staff_id": "' + str(original["staff_id"]) + '", "model": "gpt-other-sol"}')
        saved = identity_path.read_bytes()
        _ = self.successful("implement", "--to", name)
        command = self.native.fixture.world.requests[-1][1]
        self.assertEqual(command[command.index("--model") + 1], "gpt-kept-sol")
        self.assertEqual(identity_path.read_bytes(), saved)
        self.assertEqual(self.assignment_records()[name], original)
        self.assertEqual(self.turn_starts, 2)

    def test_changed_model_config_takes_effect_on_the_next_launch(self) -> None:
        self.first_assignment()
        name, original = next(iter(self.assignment_records().items()))
        _ = write_registry(self.registry, {'roles': {'worker.implement': 'codex:gpt-other-sol:max'}}, update=True)
        row = staff.by_id(staff.StaffId(str(original["staff_id"])))
        assert row is not None
        _ = self.native.fixture.world.stop(row, self.native.fixture.world)
        _ = self.successful("implement", "--to", name)
        command = self.native.fixture.world.requests[-1][1]
        self.assertEqual(command[command.index("--model") + 1], "gpt-other-sol")
        self.assertIn('model_reasoning_effort="max"', command)
        self.assertEqual(self.assignment_records()[name], original)
        self.assertEqual(self.turn_starts, 2)

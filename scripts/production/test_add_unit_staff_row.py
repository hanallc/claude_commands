"""Unit admission preserves its staff identity and requires an explicit parent move."""
from __future__ import annotations

import argparse
import os
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.agents import pane_record
from scripts.herdr import pane_reader, herdr
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file, unit_membership, fixture_runtime_id
from scripts.production.add_unit_test_support import AddUnitTestCase, configure_test_zone, fixture_claude_pane_launch
from scripts.production.cli_fixture import invoke_cli
from scripts.production import add_unit
from scripts.production.production_doc import read_production
from scripts.lib import build_folders, models_registry
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_main_checkout_fixture


def setUpModule() -> None:
    configure_test_zone()


class AddUnitStaffRowTests(AddUnitTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), "origin", self.checkout)

    def test_unit_name_is_refused_before_create_resume_or_attach(self) -> None:
        identity = fixture_runtime_id("unit-to-resume")
        repository = self.repository_state()
        state = self.staff.staff_file.read_bytes()
        cases = (
            ("create-unit", ()),
            ("resume-unit", ("--resume", identity, "--cwd", str(self.checkout))),
            ("attach-unit", ("--attach", identity, "--cwd", str(self.checkout))),
        )
        for name, arguments in cases:
            with self.subTest(name=name):
                result = self.cli(name, "--plan", "docs/plans/given.md", *arguments)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (2, "", f"StaffRefused: unit name {name!r} must not end in -unit\n"))
                self.assertEqual(self.staff.staff_file.read_bytes(), state)
                self.assertEqual(self.repository_state(), repository)
                self.assertEqual(self.herdr_calls(), [])

    def test_unit_under_another_showrunner_refuses_with_move_command_without_adding_rows_or_tabs(self) -> None:
        row = unit_membership("sdlc", "alpha")
        before = self.staff.staff_file.read_bytes()
        repository = self.repository_state()

        result = self.cli("alpha", "--plan", "docs/plans/given.md")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr,
                         "add_unit: alpha is under sdlc; to move it, run: staff.py move sdlc/alpha build-followups\n")
        self.assertEqual(staff.snapshot().find(kind="unit"), [row])
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual(self.repository_state(), repository)
        self.assertFalse(any(command[2] in ("agent", "tab") or command[2:4] in (
            ["pane", "close"], ["workspace", "create"],
        ) for command in self.herdr_calls()))

    def test_namesake_admission_retains_the_intent_when_an_override_changes_under_its_claim(self) -> None:
        cases = (("bare", False, False), ("qualified", True, False), ("enrolled", True, True), ("drop", False, False))
        for suffix, already_qualified, rerun in cases:
            with self.subTest(case=suffix):
                self.check_namesake_launch(suffix, already_qualified, rerun)

    def check_namesake_launch(self, suffix: str, already_qualified: bool, rerun: bool) -> None:
        from scripts.accounts.test_role_map import set_fixture_test_route

        set_fixture_test_route(Path(self.env["HOME"]), claude="claude2")
        self.use_test_production()
        name = f"i1716-00e4a339-5-duplicate-{suffix}"
        parent = f"i1716-00e4a339-5-east-{suffix}"
        first_checkout = self.root / f"{suffix}-trunk"
        self.seed.copy_to(first_checkout, self.root / f"{suffix}-origin.git")
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), build_folders.repo_word(first_checkout), first_checkout)
        relative_doc = self.doc.relative_to(self.checkout)
        _ = self.staff.record_production(parent, first_checkout / relative_doc,
                                         log=self.log.relative_to(self.checkout))
        qualified = f"unit.{parent}/{name}.model"
        bare = f"unit.{name}.model"
        key = qualified if already_qualified else bare
        registry = write_registry(self.agent_config, {"roles": {"unit.model": "claude:opus:high", key: "claude:sonnet:high"}})
        apply = models_registry.apply_unit_rekey
        def change_registry(edit: models_registry.ConditionalUnitRekey,
                            current: Callable[[], models_registry.ProspectiveUnitOwner],
                            ) -> models_registry.SavedRegistry:
            _ = registry.write_text(registry.read_text().replace(f"{bare}=claude:sonnet:high",
                                                                f"{bare}=claude:sonnet:medium"))
            return apply(edit, current)

        native_process = pane_reader.native_process
        native_arguments = pane_record.process_arguments

        def fixture_process(pid: int, kind: str, reported: str | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ
                            ) -> pane_reader.NativeAgentProcess:
            observed = native_process(pid, kind, reported)
            if kind == "claude" and str(pid) == self.env.get("FAKE_CLAUDE_PID"):
                return replace(observed, environment={**observed.environment, **self.pane_environment()})
            return observed

        def fixture_arguments(pid: int) -> list[str]:
            if str(pid) == self.env.get("FAKE_CLAUDE_PID"):
                return ["claude", *self.agent_arguments()]
            return native_arguments(pid)

        def reset_pane() -> None:
            (self.state / "claude-arguments.jsonl").unlink(missing_ok=True)
            (self.state / f"herdr-live-{herdr.SHARED_SESSION}").unlink(missing_ok=True)

        reset_pane()
        with (patch.object(pane_reader, "native_process", side_effect=fixture_process),
              patch.object(pane_record, "process_arguments", side_effect=fixture_arguments)):
            with self.subTest(launch="first namesake"):
                with (patch.object(self, "production_name", parent), patch.object(self, "checkout", first_checkout)):
                    _ = self.successful(name, "--standby", "--code-mode", "--timeout", "10")
                self.assert_director_flags("sonnet", "high")
            original, = [row for row in staff.snapshot().find(kind="test_unit") if row.name == name]
            self.assertEqual(original.current_session, self.env["FAKE_CLAUDE_SESSION_ID"])
            first_arguments = self.agent_arguments()
            # Reset the transport for the next private pane.
            reset_pane()
            before = self.staff.staff_file.read_bytes()
            calls = self.herdr_calls()
            parent_dir = self.checkout / ".git" / "add-unit-intents"
            before_registry = registry.read_bytes()
            if not already_qualified:
                with patch.object(models_registry, "apply_unit_rekey", side_effect=change_registry):
                    result = self.cli(name, "--standby", "--code-mode")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("changed", result.stderr)
                self.assertEqual(self.staff.staff_file.read_bytes(), before)
                self.assertEqual(self.herdr_calls(), calls)
                self.assertIn(f"{bare}=claude:sonnet:medium", registry.read_text())
                self.assertEqual([row for row in staff.snapshot().find(kind="test_unit") if row.name == name], [original])
                pending = list(parent_dir.glob(f"*/{name}.json"))
                self.assertEqual([path.name for path in pending], [name + ".json"])
                if suffix == "drop":
                    arguments = ["--production", self.production_name, name, "--drop-launch-intent"]
                    changed = registry.read_bytes()
                    result = invoke_cli(add_unit, lambda: add_unit.main(arguments), arguments, self.env, self.checkout,
                                        production_state=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(pending[0].exists())
                    self.assertEqual(registry.read_bytes(), changed)
                    self.assertEqual(self.herdr_calls(), calls)
            request_launch = add_unit.launch_request

            def fixture_request(args: argparse.Namespace, *, record: staff.StaffSnapshot | None = None,
                                allow_namesakes: bool = True,
                                profile_snapshot: models_registry.RegistryEditBase | None = None
                                ) -> add_unit.RequestedUnitLaunch:
                return request_launch(args, record=record, allow_namesakes=allow_namesakes,
                                      profile_snapshot=profile_snapshot)

            # The fixture prepares Herdr before the CLI reads the registry.
            with patch.object(add_unit, "launch_request", side_effect=fixture_request):
                with self.subTest(launch="second namesake"):
                    _ = self.successful(name, "--standby", "--code-mode", "--timeout", "10")
                    self.assert_director_flags("opus", "high")
                    second_arguments = self.agent_arguments()
                    self.assertNotEqual(first_arguments[first_arguments.index("--model") + 1],
                                        second_arguments[second_arguments.index("--model") + 1])
                if rerun:
                    with self.subTest(launch="enrolled namesake without resume"):
                        before_rerun = self.staff.staff_file.read_bytes()
                        starts = sum(fixture_claude_pane_launch(command) for command in self.herdr_calls())
                        result = self.successful(name, "--code-mode", "--timeout", "10")
                        self.assertIn(f"{name} started:", result.stdout)
                        self.assertEqual(self.staff.staff_file.read_bytes(), before_rerun)
                        self.assertEqual(sum(fixture_claude_pane_launch(command) for command in self.herdr_calls()),
                                         starts)
            if already_qualified:
                self.assertEqual(registry.read_bytes(), before_registry)
        snapshot = staff.authority_snapshot()
        owners = [row for row in snapshot.find(kind="test_unit") if row.name == name]
        self.assertCountEqual([row.name for row in owners], [name, name])
        with self.assertRaisesRegex(ValueError, f"ambiguous unit.*{parent}/{name}"):
            _ = models_registry.resolve_profile_owner("unit", name, snapshot)
        rows = models_registry.parse_registry(registry.read_text())["roles"]
        self.assertEqual(rows[qualified], "claude:sonnet:high" if already_qualified else "claude:sonnet:medium")
        self.assertNotIn(bare, rows)
        self.assertNotIn(f"unit.{self.production_name}/{name}.model", rows)
        with patch.dict(os.environ, self.env):
            configuration = models_registry.preview_snapshot()
        for production, source in ((parent, qualified), (self.production_name, "unit.model")):
            owner = models_registry.resolve_profile_owner("unit", f"{production}/{name}", snapshot)
            self.assertEqual(models_registry.resolve_owned_profile(owner, configuration).key, source)
        self.assertEqual(list(parent_dir.glob(f"*/{name}.json")), [])

    def test_same_showrunner_returns_the_existing_unit_without_writing(self) -> None:
        with (patch.dict(os.environ, self.env),
              isolated_staff_file(self.staff.staff_file, self.env)):
            production = read_production(self.production_name)
            row = unit_membership(self.production_name, "alpha")
            before = self.staff.staff_file.read_bytes(), self.staff.staff_file.stat().st_mtime_ns
            with patch.object(staff, "ensure", wraps=staff.ensure) as ensure:
                found = add_unit.ensure_staff_unit(production, "alpha")
            self.assertEqual(found, row)
            ensure.assert_not_called()
            self.assertEqual((self.staff.staff_file.read_bytes(), self.staff.staff_file.stat().st_mtime_ns), before)
        self.assertEqual(self.herdr_calls(), [])

    def test_missing_unit_is_added_under_the_requested_showrunner(self) -> None:
        with (patch.dict(os.environ, self.env),
              isolated_staff_file(self.staff.staff_file, self.env)):
            production = read_production(self.production_name)
            _ = add_unit.ensure_staff_showrunner(production)
            before = staff.snapshot()
            worktree = self.root / "project-alpha"
            _ = self.git("worktree", "add", "-b", "build-followups-alpha", str(worktree), "build-followups")
            row = add_unit.ensure_staff_unit(production, "alpha",
                                             worktree=staff.PresentWorktree("natedev", worktree),
                                             runtime_id=fixture_runtime_id("new-alpha-unit-backend"))
            parent = before.by_path(self.production_name)
            self.assertIsNotNone(parent)
            assert parent is not None
            self.assertEqual((row.kind, row.name, row.parent), ("unit", "alpha", staff.ReportsTo(parent.id)))
            self.assertCountEqual(staff.snapshot().rows, (*before.rows, row))
        self.assertEqual(self.herdr_calls(), [])


if __name__ == "__main__":
    _ = unittest.main()

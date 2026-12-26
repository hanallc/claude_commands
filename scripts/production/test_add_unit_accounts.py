"""Exercise add_unit through its command line with isolated git and launcher state."""

from __future__ import annotations

import argparse
import io
import json
import os
import tomllib
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch
from uuid import uuid4
from subprocess import CompletedProcess

from scripts.production import add_unit, unit_config
from scripts.lib import autocompact, models_registry
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.test_models_registry import registry_text, write_registry
from scripts.agents import inventory, member_launch, pane_record
from scripts.accounts import accounts, role_map, worker_names
from scripts.accounts.test_role_map import set_fixture_test_route
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch
from scripts.lint.memory_test_support import write_main_checkout_fixture
from scripts.message import sessions
from scripts.whoami import agent_accounts
from scripts.whoami.account_test_support import write_codex_auth


from scripts.production.add_unit_test_support import AddUnitTestCase, configure_test_zone
from scripts.production import staff
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli
from scripts.production.production_doc import Production, Refusal, read_production
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, unit_membership


def setUpModule() -> None:
    configure_test_zone()


PILOT_PROFILE = "codex:astra:xhigh"


@dataclass(frozen=True)
class PilotLaunchFixture:
    name: str
    parent: staff.StaffRow
    registry: Path
    remote: Path
    account_home: Path
    account_note: Path
    workers: Path


def prepare_pilot_launch(case: AddUnitTestCase) -> PilotLaunchFixture:
    prefix = f"i1716-{uuid4().hex[:12]}-9"
    parent_name = prefix + "-parent"
    path = case.checkout / "docs/plans" / f"{parent_name}-production.md"
    _ = path.write_bytes(case.doc.read_bytes())
    _ = case.git("add", str(path))
    _ = case.git("commit", "-m", "Add the test production")
    _ = case.git("push", "origin", "HEAD")
    parent = case.staff.record_production(parent_name, path, log=Path(f"docs/plans/{parent_name}-log.md"))
    case.production_name = parent_name

    registry = ImmutableGitSeed.create(case.root / "pilot-models", "main", "Pilot Test", "pilot@example.invalid", {
        "config/models.conf": registry_text({'roles': {'unit': 'claude:opus:high'}},
                                            base_text=case.agent_config.read_text()),
    })
    model_file = registry.checkout / "config/models.conf"
    case.env.update(MODELS_CONFIG_FILE=str(model_file), MODELS_CONFIG_PUBLISH="1", MODELS_CONFIG_TIER_ONLY="1")
    _ = case.enterContext(patch.object(models_registry, "DEFAULT_PATH", model_file))
    _ = case.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
    codex, note, workers = write_pilot_account(case.env)
    logins = {codex: "pilot@example.invalid", codex.with_name(".codex3"): "other@example.invalid"}

    def pilot_login(home: Path | None = None) -> str | None:
        return logins.get(home) if home is not None else None

    _ = case.enterContext(patch.object(agent_accounts, "codex_email_on_disk", side_effect=pilot_login))
    return PilotLaunchFixture(prefix + "-pilot", parent, model_file, registry.origin, codex, note, workers)


def write_pilot_account(environment: dict[str, str]) -> tuple[Path, Path, Path]:
    home = Path(environment["HOME"])
    codex = home / ".codex2"
    codex.mkdir()
    catalog_home = home / ".codex"
    catalog_home.mkdir(exist_ok=True)
    (codex / "models_cache.json").symlink_to(catalog_home / "models_cache.json")
    write_pilot_account_catalog(codex, "gpt-6-astra", "xhigh")
    notes = Path(environment["AGENT_NOTES_DIR"])
    note = notes / "codex2.md"
    _ = note.write_text("---\nlogin: pilot@example.invalid\nsessions: 1\n---\n")
    workers = worker_names.migrated_accounts_state(home).file
    workers.parent.mkdir(parents=True, exist_ok=True)
    _ = workers.write_text('{"workers":"codex2"}')
    write_test_codex_route(workers, "codex2")
    return codex, note, workers


def write_test_codex_route(workers: Path, label: str) -> None:
    groups = checked_groups_file(workers.with_name("groups.json"))
    stored = cast(dict[str, object], json.loads(groups.read_text())) if groups.exists() else {}
    stored["test"] = {"codex": label}
    _ = groups.write_text(json.dumps(stored))


def write_pilot_account_catalog(home: Path, model: str, effort: str) -> None:
    _ = (home / "models_cache.json").write_text(json.dumps({"models": [{
        "slug": model, "visibility": "list", "supported_reasoning_levels": [{"effort": effort}],
    }]}) + "\n")


def pilot_cli(case: AddUnitTestCase, name: str, *options: str, profile: str = PILOT_PROFILE) -> CompletedProcess[str]:
    case.prepare_herdr_launch(name, *options)
    command = ["--production", case.production_name, name, *options, "--profile", profile]
    return invoke_cli(add_unit, lambda: add_unit.main(command), command, case.env, case.checkout, production_state=True)


@final
class AddUnitAccountsTests(AddUnitTestCase):
    fixture_only_processes = True

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": "/proc"})))
        super().setUp()
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), "origin", self.checkout)

    def test_existing_unit_profile_and_account_follow_its_stored_kind(self) -> None:
        production = read_production(self.production_name)
        test_parent = replace(production.owner, id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())),
                              kind="test_showrunner", name="fixture-test-parent")
        test_production = replace(production, owner=test_parent, name=test_parent.name)
        cases: tuple[tuple[Production, staff.Kind, str], ...] = (
            (production, "unit", "i1716-prefixed-live"), (test_production, "test_unit", "fixture-test"))
        for parent, kind, name in cases:
            with self.subTest(kind=kind):
                identity = staff.StaffId(str(uuid4()))
                row = staff.StaffRow(identity, kind, name, staff.ReportsTo(parent.owner.id),
                                     current_session=identity, unit_type=staff.UnitDetails("direct"))
                record = staff.StaffSnapshot((production.owner, test_parent, row))
                request = add_unit.RequestedUnitLaunch(production=parent, branch=name, worktree=self.checkout,
                    requested_name=name, unit=name, plan=add_unit.PlanGiven(Path("docs/plans/given.md")),
                    port=add_unit.OmittedCell(),
                    session=add_unit.ResumedSession(identity, self.checkout), timeout=10)
                registry = write_registry(self.root / "models.conf", {"roles": {f"unit.{name}": "claude:opus:medium"}})
                with (staff.supplied_snapshot(record), patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
                      patch.object(accounts, "account_for_group_launch", return_value=accounts.NamedAccount("claude1", self.root)) as select):
                    snapshot = models_registry.preview_snapshot()
                    selected = add_unit.unit_profile_owner(request.production, request.unit_id, record, "fixture-intent")
                    assert isinstance(selected, models_registry.EnrolledProfileOwner)
                    self.assertEqual(selected.kind, kind)
                    is_test = kind == "test_unit"
                    self.assertEqual(add_unit.has_unit_launch_profile(parent, name, record, snapshot), is_test)
                    _ = add_unit.account_for_launch(request)
                    self.assertEqual(cast(dict[str, object], select.call_args.kwargs).get("test_role", False), is_test)

    def test_account_fixture_refuses_an_unexpected_pid_probe(self) -> None:
        self.assertEqual(os.environ["HERDR_PROC"], str(self.root / "proc"))
        with self.assertRaisesRegex(AssertionError, "unexpected process start probe"):
            _ = sessions.process_start(991099)
        with self.assertRaisesRegex(AssertionError, "unexpected liveness probe"):
            os.kill(991099, 0)

    def test_explicit_account_environment_omits_every_prepared_removal(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        flags = ("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                 "--cwd", str(prior), "--account", "claude2")
        self.prepare_herdr_launch(*flags)
        prepared = accounts.PreparedAccount({"ACCOUNT_TEST_VARIABLE": "selected", "CLAUDE_CODE_OAUTH_TOKEN": "remove-me"},
                                             frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))
        with patch.dict(os.environ, self.env), patch.object(accounts, "prepared_account", return_value=prepared):
            code = add_unit.main(["--production", self.production_name, *flags])
        self.assertEqual(code, 0)
        self.assertEqual(self.pane_environment()["ACCOUNT_TEST_VARIABLE"], "selected")
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", self.pane_environment())
        self.assertNotIn("claude", self.agent_arguments())
        self.assertFalse(any(argument.endswith("accounts.py") for argument in self.agent_arguments()))

    def test_prepared_account_refusal_happens_before_any_herdr_call(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        _ = self.prepare_unit_account("claude3")
        errors = io.StringIO()
        with (patch.dict(os.environ, self.env), redirect_stderr(errors),
              patch.object(accounts, "prepared_account", return_value=accounts.AccountRefused("account logged out")) as prepared):
            code = add_unit.main(["--production", self.production_name, "alpha", "docs/plans/given.md",
                                  "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--account", "claude3"])
        self.assertEqual(code, 2)
        self.assertIn("account logged out", errors.getvalue())
        prepared.assert_called_once_with("claude3", resume=True)
        self.assertEqual(self.herdr_calls(), [])

    def test_attach_refuses_unclear_source_account_before_stopping(self) -> None:
        prior, trace = self.prepare_attach()
        with patch.object(inventory, "listing", return_value=[]):
            result = self.cli("alpha", "--attach", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("source account is unclear", result.stderr)
        self.assertEqual(trace, [])

    def test_herdr_resume_uses_group_account_and_configured_model(self) -> None:
        self.write_agent_config(director="sonnet:high")
        directory = self.prepare_unit_account("claude3")
        prior = self.root / "prior-session"
        prior.mkdir()
        # The pane mark joins its unit only through the unit's staff row.
        row = unit_membership("build-followups", "alpha")
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", self.unit_tree("alpha")), expected=row.worktree)
        self.persist_herdr_unit("alpha", prior)
        transcript = Path(self.env["HOME"]) / ".claude/projects/project/62ccbd64-f22e-5647-b20e-7899aa39d766.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = transcript.write_text('\n'.join([json.dumps({"type": "assistant", "message": {"model": "opus"}}),
            json.dumps({"type": "user", "message": {"model": "ignored"}}),
            json.dumps({"type": "assistant", "message": {"model": "<synthetic>"}}), "{partial"]))
        result = self.successful("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertIn("herdr session attach agents, workspace build-followups, tab alpha", result.stdout)
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))
        self.assertEqual(self.agent_arguments()[:4], ["--model", "sonnet", "--effort", "high"])
        self.assertIn(["--session", "alpha", "server", "stop"], self.herdr_calls())

    def test_herdr_resume_without_transcript_uses_director_model(self) -> None:
        self.write_agent_config(director="sonnet:high")
        prior = self.root / "prior-session"
        prior.mkdir()
        self.persist_herdr_unit("alpha", prior)
        _ = self.successful("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        self.assertEqual(self.agent_arguments()[:2], ["--model", "sonnet"])
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(Path(self.env["HOME"]) / ".claude2"))

    def test_named_unit_account_paths_are_literal_pane_environment_values(self) -> None:
        home = self.root / "home with 'quotes' $()"
        _ = Path(self.env["HOME"]).rename(home)
        self.env["HOME"] = str(home)
        self.env["NOTIFIER_SESSIONS_DIR"] = str(home / ".claude/sessions")
        self.env["CLAUDE_CONFIG_DIR"] = str(self.root / "caller account")
        directory = self.prepare_unit_account("claude3")
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))
        self.assertEqual(self.pane_environment()["CLAUDE_CODE_REMOTE_MEMORY_DIR"], str(home / ".claude"))
        self.assertNotIn("CLAUDE_TEST_SECRET", self.pane_environment())
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", self.pane_environment())

    def test_selected_account_launch_never_reads_shutdown_holds(self) -> None:
        self.env["CLAUDE_CONFIG_DIR"] = str(self.root / "caller account")
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(Path(self.env["HOME"]) / ".claude2"))

    def test_better_candidate_after_readiness_keeps_the_stored_group_account(self) -> None:
        """Better readings neither replace the stored group nor the checked launch account."""
        directory = self.prepare_unit_account("claude3")
        ensure_worktree = add_unit.ensure_worktree

        def change_role_after_worktree(request: add_unit.UnitLaunch) -> None:
            ensure_worktree(request)
            _ = self.prepare_unit_account("claude1")
            self.quota_reading("claude-1@example.invalid", 1, 1)
            _ = self.select_unit_account("claude3")

        with (
            patch.dict(os.environ, self.env),
            patch.object(accounts, "role_account", wraps=accounts.role_account) as selection,
            patch.object(accounts, "check", wraps=accounts.check) as readiness,
            patch.object(add_unit, "ensure_worktree", side_effect=change_role_after_worktree),
        ):
            result = add_unit.main([
                "--production", self.production_name, "alpha", "docs/plans/given.md",
            ])

        self.assertEqual(result, 0)
        selection.assert_called_once_with("unit")
        self.assertIn("claude3", [call.args[0] for call in readiness.call_args_list])
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))
        self.assertTrue((directory.parent / ".claude1").exists())
        with patch.dict(os.environ, self.env):
            self.assertEqual(
                accounts.role_account("unit"),
                accounts.NamedAccount("claude3", directory),
            )

    def test_new_claude2_unit_passes_its_numbered_account_variables(self) -> None:
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(Path(self.env["HOME"]) / ".claude2"))
        self.assertEqual(self.pane_environment()["CLAUDE_CODE_REMOTE_MEMORY_DIR"], str(Path(self.env["HOME"]) / ".claude"))

    def test_new_claude_test_merge_starts_on_the_test_account(self) -> None:
        self.check_new_claude_test_unit_account("merge")

    def test_new_claude_test_director_starts_on_the_test_account(self) -> None:
        self.check_new_claude_test_unit_account("direct")

    def test_new_claude_test_style_starts_on_the_test_account(self) -> None:
        self.check_new_claude_test_unit_account("style")

    def check_new_claude_test_unit_account(self, unit_type: staff.UnitType) -> None:
        test_home = self.prepare_unit_account("claude3")
        _ = self.select_unit_account("claude2")
        set_fixture_test_route(Path(self.env["HOME"]), claude="claude3")
        self.use_test_production()
        name = f"launch-{unit_type}"
        _ = self.successful(name, "--unit-type", unit_type, "--code-mode")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(test_home))
        with patch.dict(os.environ, self.env):
            row = staff.initial_snapshot().by_current_session(self.env["FAKE_CLAUDE_SESSION_ID"])
        assert row is not None
        self.assertEqual((row.name, row.kind, row.unit_type), (name, "test_unit", staff.UnitDetails(unit_type)))

    def test_new_named_unit_passes_selected_account_variables(self) -> None:
        self.write_agent_config()
        _ = write_registry(self.agent_config, {"compact_windows": {"unit": "250k"}}, update=True)
        directory = self.prepare_unit_account("claude3")
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))
        arguments = self.agent_arguments()
        self.assertEqual(arguments.count("--autocompact"), 1)
        self.assertEqual(arguments[arguments.index("--autocompact") + 1], "250k")

    def test_explicit_unit_account_move_passes_prepared_account_variables(self) -> None:
        _ = write_registry(self.agent_config, {'roles': {'unit.alpha': 'codex:gpt-test:medium', 'unit': 'claude:sonnet:high'}})
        directory = self.prepare_unit_account("claude3")
        prior = self.root / "prior-session"
        prior.mkdir()
        with patch.object(add_unit, "unit_profile_snapshot", side_effect=AssertionError("live move read a test profile")):
            _ = self.successful("alpha", "docs/plans/given.md",
                "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--account", "claude3")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))
        self.assert_director_flags("sonnet", "high")

    def test_manual_unit_resume_uses_changed_director_configuration(self) -> None:
        self.write_agent_config(director="sonnet:high")
        directory = self.prepare_unit_account("claude3")
        self.persist_unit_account(directory, session="alpha", model="opus")
        prior = self.root / "prior-session"
        prior.mkdir()
        _ = self.successful("alpha", "docs/plans/given.md",
            "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")

    def test_resume_autocompact_is_recorded_and_passed_to_claude(self) -> None:
        self.write_agent_config()
        _ = write_registry(self.agent_config, {"compact_windows": {"unit": "250k"}}, update=True)
        prior = self.root / "prior-session"
        prior.mkdir()
        _ = self.successful("alpha", "docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766",
                            "--cwd", str(prior), "--autocompact", "200k")
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--resume"):arguments.index("--resume") + 4],
                         ["--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--autocompact", "200k"])
        with patch.dict(os.environ, self.env):
            self.assertEqual(autocompact.recorded("62ccbd64-f22e-5647-b20e-7899aa39d766"), "200k")

    def test_registered_unit_autocompact_records_without_new_work_checks(self) -> None:
        _ = self.commit_row_off_the_naming_pattern(session_id="3001165e-ca76-59c2-9490-878224585fad")
        before = self.repository_state()
        result = self.set_unit_autocompact("200k")
        self.assertEqual(result.stdout.strip(),
                         "trunk: auto-compact 200k applies to session 3001165e-ca76-59c2-9490-878224585fad at its next restart")
        with patch.dict(os.environ, self.env):
            self.assertEqual(autocompact.recorded("3001165e-ca76-59c2-9490-878224585fad"), "200k")
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.herdr_calls(), [])

    def test_registered_unit_autocompact_auto_deletes_the_record(self) -> None:
        _ = self.commit_row_off_the_naming_pattern(session_id="3001165e-ca76-59c2-9490-878224585fad")
        with patch.dict(os.environ, self.env):
            autocompact.record("3001165e-ca76-59c2-9490-878224585fad", "200k")
        result = self.set_unit_autocompact("auto")
        self.assertIn("the saved setting applies", result.stdout)
        with patch.dict(os.environ, self.env):
            self.assertEqual(autocompact.recorded("3001165e-ca76-59c2-9490-878224585fad"), "")
        self.assertEqual(self.herdr_calls(), [])

    def test_autocompact_refusals_launch_nothing_and_record_nothing(self) -> None:
        prior = self.root / "prior-session"
        prior.mkdir()
        before = self.repository_state()
        for flags, reason in ((("--autocompact", "200k"), "--autocompact requires --resume"),
                              (("--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--autocompact", "50k"),
                               "outside 100k to 1M"),
                              (("--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--autocompact", "big"),
                               "token count such as 200k")):
            with self.subTest(flags=flags):
                result = self.cli("alpha", "docs/plans/given.md", *flags)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn(reason, result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.servers_started(), [])
        self.assertFalse((Path(self.env["HOME"]) / ".local/state/unit-launch").exists())

    def test_unit_resume_uses_its_group_account_instead_of_its_pane_account(self) -> None:
        old = self.prepare_unit_account("claude2")
        caller = self.prepare_unit_account("claude3")
        selected = self.prepare_unit_account("claude1")
        self.env["CLAUDE_CONFIG_DIR"] = str(caller)
        self.persist_unit_account(old, session="alpha")
        prior = self.root / "prior-session"
        prior.mkdir()
        self.prepare_herdr_launch("alpha", "docs/plans/given.md",
                                  "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior))
        with (patch.dict(os.environ, self.env),
              patch.object(accounts, "prepared_account", wraps=accounts.prepared_account) as prepared):
            code = add_unit.main(["--production", self.production_name, "alpha", "docs/plans/given.md",
                "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior)])
        self.assertEqual(code, 0)
        prepared.assert_any_call("claude1", resume=True)
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(selected))
        self.assertIn("--resume 62ccbd64-f22e-5647-b20e-7899aa39d766", self.launch_command())

    def test_unit_resume_without_recorded_account_uses_configured_units(self) -> None:
        """F004: no retained account is needed once the group is configured."""
        directory = self.prepare_unit_account("claude1")
        prior = self.root / "prior-session"
        prior.mkdir()
        _ = self.successful("alpha", "docs/plans/given.md",
            "--resume", "9c4ae85d-eb74-56be-a309-c9d336878d2b", "--cwd", str(prior))
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))

    def test_unit_resume_refuses_config_directory_outside_configured_account(self) -> None:
        """F004: an explicit directory cannot replace the units account."""
        directory = self.root / "external account with spaces"
        directory.mkdir()
        _ = self.prepare_unit_account("claude1")
        before = self.repository_state()
        result = self.cli("alpha", "docs/plans/given.md",
            "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.checkout), "--config-dir", str(directory))
        self.assertEqual(result.returncode, 2)
        self.assertIn("claude1", result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.events("systemd-run"), [])

    def test_unit_resume_refuses_missing_directory_that_differs_from_configured_default(self) -> None:
        """F004: an override mismatch names configuration, not a missing former account."""
        directory = self.root / "gone-account"
        prior = self.root / "prior-session"
        prior.mkdir()
        before = self.repository_state()
        result = self.cli("alpha", "docs/plans/given.md",
            "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--config-dir", str(directory))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("units account is claude2", result.stderr)
        self.assertIn("--account and --config-dir must name claude2", result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.servers_started(), [])

    def test_resumed_unit_uses_director_configuration_over_the_requested_model(self) -> None:
        self.write_agent_config(director="sonnet:high")
        directory = self.prepare_unit_account("claude3")
        prior = self.root / "prior-session"
        prior.mkdir()
        _ = self.successful("alpha", "docs/plans/given.md",
            "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(prior), "--account", "claude3", "--model", "opus")
        arguments = self.agent_arguments()
        self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")
        self.assertNotIn(str(directory), self.launch_command())

    def test_unit_resume_refuses_account_that_differs_from_configured_units(self) -> None:
        """F004: --account must agree with the configured group."""
        _ = self.prepare_unit_account("claude2")
        _ = self.prepare_unit_account("claude1")
        before = self.repository_state()
        result = self.cli("alpha", "docs/plans/given.md",
            "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.checkout), "--account", "claude2")
        self.assertEqual(result.returncode, 2)
        self.assertIn("claude1", result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.events("systemd-run"), [])

    def test_unconfigured_units_refuse_new_standby_and_resume_without_writes(self) -> None:
        """F004: every unit launch mode requires explicit configuration."""
        with patch.dict(os.environ, self.env):
            checked_groups_file(accounts.groups_file()).unlink()
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        for mode in (("docs/plans/given.md",), (),
                     ("docs/plans/given.md", "--resume", "62ccbd64-f22e-5647-b20e-7899aa39d766", "--cwd", str(self.checkout))):
            with self.subTest(mode=mode):
                result = self.cli("alpha", *mode)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("accounts.py move units <claudeN>", result.stderr)
                self.assert_no_launch_change(document, head)
                self.assertFalse((Path(self.env["HOME"]) / ".local/state/accounts/groups.json").exists())

    def test_new_unit_refuses_unfit_configured_account_without_default_fallback(self) -> None:
        """F004: a configured account cannot silently fall back to default."""
        directory = self.select_unit_account("claude3")
        directory.mkdir()
        before = self.repository_state()
        result = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2)
        self.assertIn("claude3", result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(self.events("systemd-run"), [])

    def test_new_unit_and_standby_use_configured_units_despite_showrunner_caller(self) -> None:
        """F004: caller identity does not decide either new unit launch mode."""
        caller = self.prepare_unit_account("claude3")
        directory = self.prepare_unit_account("claude1")
        self.env["CLAUDE_CONFIG_DIR"] = str(caller)
        path = checked_groups_file(Path(self.env["HOME"]) / ".local/state/accounts/groups.json")
        _ = path.write_text(json.dumps({"units": "claude1", "showrunners": "claude3"}))
        for name, mode in (("alpha", ("docs/plans/given.md",)), ("beta", ())):
            with self.subTest(mode=mode):
                _ = self.successful(name, *mode)
                self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))

    def test_unit_accepts_explicit_account_matching_configured_units(self) -> None:
        """F004: matching --account selects no alternative account."""
        _ = write_registry(self.agent_config, {'roles': {'unit.beta': 'codex:gpt-test:medium', 'unit': 'claude:sonnet:high'}})
        directory = self.prepare_unit_account("claude1")
        flags = ["alpha", "docs/plans/given.md", "--account", "claude1"]
        arguments = ["--production", self.production_name, *flags, "--profile", "codex:gpt-test:medium"]
        before = self.agent_config.read_bytes()
        with patch.object(add_unit, "unit_profile_snapshot", side_effect=AssertionError("live launch read a test profile")):
            refused = invoke_cli(add_unit, lambda: add_unit.main(arguments), arguments, self.env, self.checkout,
                                 production_state=True)
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn(f"The production {self.production_name} is live.", refused.stderr)
            self.assertIn("--account claude1.", refused.stderr)
            self.assertNotIn("--profile", refused.stderr)
            self.assertEqual(self.herdr_calls(), [])
            self.assertEqual(self.agent_config.read_bytes(), before)
            _ = self.successful(*flags)
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))
        self.assert_director_flags("sonnet", "high")

    def test_units_and_showrunners_may_share_the_launch_account(self) -> None:
        """F004: sharing one account is valid configuration."""
        directory = self.prepare_unit_account("claude1")
        path = checked_groups_file(Path(self.env["HOME"]) / ".local/state/accounts/groups.json")
        _ = path.write_text(json.dumps({"units": "claude1", "showrunners": "claude1"}))
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assertEqual(self.pane_environment()["CLAUDE_CONFIG_DIR"], str(directory))

    def test_sonnet_director_row_changes_launch_model_and_effort(self) -> None:
        self.write_agent_config(director="sonnet:xhigh")
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assert_director_flags("sonnet", "xhigh")

    def test_director_row_without_effort_refuses_the_launch(self) -> None:
        self.write_agent_config(director="opus")
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr.strip(), "add_unit: ERROR: expected <family>:<model>:<effort>. "
                         + "Run agents set-model units <model> <effort> to set the model.")
        self.assert_no_launch_change(document, head)

    def test_a_unit_with_its_own_claude_model_starts_on_claude_when_the_role_names_codex(self) -> None:
        _ = write_registry(self.agent_config, {'roles': {'unit': 'codex:gpt-test:high', 'unit.alpha': 'claude:sonnet:xhigh'}})
        _ = self.successful("alpha", "docs/plans/given.md")
        self.assert_director_flags("sonnet", "xhigh")

    def test_live_codex_unit_continues_one_start_and_resumes(self) -> None:
        starts: tuple[tuple[staff.UnitType, str], ...] = (("direct", "unit"), ("merge", "unit.live-codex-merge"))
        for unit_type, row in starts:
            with self.subTest(row=row):
                self.check_named_codex_unit_account(unit_type, live_row=row)

    def test_live_start_program_comes_from_the_unit_before_its_role(self) -> None:
        name, claude, codex = "live-program", "claude:opus:high", "codex:gpt-test:high"
        with patch.dict(os.environ, self.env):
            production = read_production(self.production_name)
        opening_file = add_unit.opening_record(production, name)
        opening_file.parent.mkdir(parents=True, exist_ok=True)

        def codex_start(role: str, opening: dict[str, str], native: str = "") -> bool:
            _ = write_registry(self.agent_config, {'roles': {'unit': role}})
            _ = opening_file.write_text(json.dumps(opening))
            with patch.dict(os.environ, self.env):
                return add_unit.live_codex_start(production, name, staff.initial_snapshot(), native)

        native = fixture_runtime_id(name)
        # An interrupted Codex start can have no session ID yet.
        with patch.object(herdr.Herdr, "panes", return_value=[]), patch.object(herdr.Herdr, "pane_activity") as activity:
            self.assertTrue(codex_start(claude, {"session_id": "", "terminal": "saved"}))
            claim = {"session_id": "", "herdr_session": "fixture", "pane": "w1:p1", "terminal": "saved", "launch_marker": "mark"}
            with (self.subTest(process="outside the pane"),
                  patch.object(herdr, "codex_processes_for_launch", return_value=[herdr.AgentProcessIdentity(7, 9)]),
                  self.assertRaisesRegex(Refusal, "still runs outside the claimed terminal")):
                _ = codex_start(claude, claim)
            with (self.subTest(process="unknown"),
                  patch.object(herdr, "codex_processes_for_launch", side_effect=herdr_types.HerdrFailure("process read failed")),
                  self.assertRaisesRegex(herdr_types.HerdrFailure, "process read failed")):
                _ = codex_start(claude, claim)
            self.assertTrue(opening_file.exists())
            with patch.object(herdr.Herdr, "panes", return_value=[{"pane_id": "w1:p1", "terminal_id": "saved"}]):
                activity.return_value = herdr.PaneRunning(("codex",))
                self.assertTrue(codex_start(claude, claim))
                activity.return_value = herdr.PaneAtShell()
                with (self.subTest(process="none"), patch.object(herdr, "codex_processes_for_launch", return_value=[]),
                      patch.object(herdr, "close_agent") as closed):
                    self.assertFalse(codex_start(claude, claim))
                    closed.assert_called_once_with("fixture", "w1:p1")
                    self.assertFalse(opening_file.exists())
                    self.assertTrue(codex_start(codex, claim))
                    self.assertEqual(closed.call_count, 2)
                    self.assertFalse(opening_file.exists())
        self.assertTrue(codex_start(claude, {"session_id": native, "terminal": "saved"}, native))
        home = Path(self.env["HOME"]) / ".claude2"
        transcript = home / "projects/fixture" / f"{native}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        startup = '{"type":"mode"}\n{"type":"attachment","attachment":{"type":"hook_success"}}\n{"type":"us'
        conversation = '{"type":"mode"}\n{"type":"user","message":{"role":"user","content":"fixture"}}\n'
        _ = transcript.write_text(conversation)
        saved = {"session_id": native, "config_dir": str(home)}
        self.assertFalse(codex_start(codex, saved))
        self.assertTrue(opening_file.exists())
        with self.subTest(claude="newer than a Codex intent"):
            intent_file = add_unit.unit_intent_path(production, name)
            intent_file.parent.mkdir(parents=True, exist_ok=True)
            _ = intent_file.write_text(json.dumps({
                **dict.fromkeys(("intent_id", "parent_id", "job", "enrollment_revision", "login", "key", "expanded_model",
                                 "revision", "service_tier"), "fixture"),
                "name": name, "account": "codex2", "profile": codex, "model": "gpt-test", "effort": "high",
                "checkout": str(self.checkout), "home": str(home)}))
            self.assertFalse(codex_start(codex, saved))
            self.assertFalse(intent_file.exists())
            self.assertTrue(opening_file.exists())
        for content in (startup, ""):
            with self.subTest(claude="no conversation", content=content):
                _ = transcript.write_text(content)
                self.assertTrue(codex_start(codex, saved))
                self.assertFalse(opening_file.exists())

        _ = transcript.write_text(conversation)
        row = fixture_member("unit", name=name, parent=staff.ReportsTo(production.owner.id), runtime_id=native)
        with self.subTest(enrolled="claude"):
            self.assertFalse(codex_start(codex, {}))
            self.assertFalse(codex_start(codex, {}, native))
        _ = staff.publish_owner(row, row.current_session, "codex", "natedev", started_at=datetime.now(timezone.utc))
        with self.subTest(enrolled="codex"):
            self.assertTrue(codex_start(claude, {}))
            self.assertTrue(codex_start(claude, {}, native))

    def test_pilot_refuses_three_unfit_accounts_before_writing_or_starting(self) -> None:
        pilot = prepare_pilot_launch(self)
        other = pilot.account_home.with_name(".codex3")
        other.mkdir()
        catalog = other / "models_cache.json"
        other_note = pilot.account_note.with_name("codex3.md")
        _ = other_note.write_text("---\nlogin: other@example.invalid\nsessions: 1\n---\n")
        with patch.dict(os.environ, self.env):
            production = read_production(pilot.parent.name)
        intent_path = add_unit.unit_intent_path(production, pilot.name)
        quota = self.root / "state/quota_alert.json"
        quota.parent.mkdir(exist_ok=True)
        account_files = (pilot.account_note, other_note, pilot.workers,
                         pilot.account_home / "models_cache.json", catalog, quota)
        unsupported = "does not support gpt-6-astra at xhigh"
        for label, login, model, effort, full, other_support, problem in (
            ("claude2", "pilot@example.invalid", "gpt-6-astra", "xhigh", False, False, "not a numbered codex account"),
            ("codex3", "pilot@example.invalid", "gpt-6-astra", "xhigh", False, False, "the codex test account is codex2"),
            ("codex2", "wrong@example.invalid", "gpt-6-astra", "xhigh", False, False, "logged in as pilot@example.invalid, not codex2"),
            ("codex2", "pilot@example.invalid", "gpt-6-sol", "xhigh", False, False, unsupported),
            ("codex2", "pilot@example.invalid", "gpt-6-astra", "high", False, False, unsupported),
            ("codex2", "pilot@example.invalid", "gpt-6-astra", "xhigh", True, False, "pilot start deferred: no-worker mode"),
            ("codex2", "pilot@example.invalid", "gpt-6-sol", "xhigh", False, True, unsupported),
            ("codex2", "pilot@example.invalid", "gpt-6-astra", "high", False, True, unsupported),
        ):
            with self.subTest(label=label, model=model, effort=effort, full=full, other_support=other_support):
                _ = pilot.account_note.write_text(f"---\nlogin: {login}\nsessions: 1\n---\n")
                write_pilot_account_catalog(pilot.account_home, model, effort)
                other_model, other_effort = ("gpt-6-astra", "xhigh") if other_support else (model, effort)
                write_pilot_account_catalog(other, other_model, other_effort)
                _ = quota.write_text(json.dumps({"no_worker_mode": full}))
                before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in account_files}
                account_homes = [sorted(home.iterdir()) for home in (pilot.account_home, other)]
                registry = pilot.registry.read_bytes(), pilot.registry.stat().st_mtime_ns
                tip = self.git("--git-dir", str(pilot.remote), "rev-parse", "main")
                repository = self.repository_state()
                staff_before = self.staff.staff_file.read_bytes()
                launches = self.herdr_calls()
                refused = pilot_cli(self, pilot.name, "--account", label)
                self.assertNotEqual(refused.returncode, 0, refused.stdout)
                self.assertIn(problem, refused.stderr)
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in account_files}, before)
                self.assertEqual([sorted(home.iterdir()) for home in (pilot.account_home, other)], account_homes)
                self.assertEqual((pilot.registry.read_bytes(), pilot.registry.stat().st_mtime_ns), registry)
                self.assertEqual(self.git("--git-dir", str(pilot.remote), "rev-parse", "main"), tip)
                self.assertEqual((self.repository_state(), self.staff.staff_file.read_bytes()), (repository, staff_before))
                self.assertEqual(self.herdr_calls(), launches)
                self.assertFalse(intent_path.exists())
                self.assertFalse(add_unit.opening_record(production, pilot.name).exists())
                self.assertFalse(self.unit_tree(pilot.name).exists())
                self.assertFalse(production.log.exists())

        self.production_name = "build-followups"
        _ = self.successful("fixture-claude-control")
        self.assert_director_flags("opus", "high")
        self.assertEqual(Path(self.pane_environment()["CLAUDE_CONFIG_DIR"]), pilot.account_home.with_name(".claude2"))

    def test_named_codex_unit_reuses_its_pending_account_after_authority_returns(self) -> None:
        self.use_test_production()
        for unit_type in ("merge", "direct", "style"):
            with self.subTest(unit_type=unit_type):
                self.check_named_codex_unit_account(unit_type)

    def test_live_codex_unit_drops_an_empty_start_and_uses_the_current_role(self) -> None:
        self.check_named_codex_unit_account("direct", live_row="unit.live-dropped-direct", empty=True)

    def test_live_codex_unit_takes_the_row_of_a_claude_start_without_a_conversation(self) -> None:
        self.check_named_codex_unit_account("direct", live_row="unit.live-codex-direct", enrolled=True)

    def test_the_plan_of_a_stopped_codex_brief_unit_gives_its_row_to_the_new_session(self) -> None:
        self.check_named_codex_unit_account("direct", live_row="unit.live-codex-direct", brief=True)

    def check_named_codex_unit_account(self, unit_type: staff.UnitType, *, live_row: str = "", empty: bool = False,
                                       enrolled: bool = False, brief: bool = False) -> None:
        live = bool(live_row)
        name = f"live-{'dropped' if empty else 'codex'}-{unit_type}" if live else f"i1716-00e4a339-5-codex-{unit_type}"
        identity = fixture_runtime_id(name)
        roles = {'unit': 'claude:opus:high', live_row or f'unit.{name}': 'codex:gpt-test:high'}
        _ = write_registry(self.agent_config, {'roles': roles})
        home = Path(self.env["HOME"])
        codex = home / ".codex2"
        codex.mkdir(exist_ok=True)
        write_codex_auth(codex, "pilot@example.invalid")
        _ = (Path(self.env["AGENT_NOTES_DIR"]) / "codex2.md").write_text(
            "---\nlogin: pilot@example.invalid\nsessions: 1\n---\n")
        workers = worker_names.migrated_accounts_state(home).file
        workers.parent.mkdir(parents=True, exist_ok=True)

        def select_account(label: str) -> None:
            if live:
                _ = workers.write_text(json.dumps({"workers": label}))
            else:
                write_test_codex_route(workers, label)

        _ = workers.write_text('{"workers":"codex1"}')
        select_account("codex2")
        attempts: list[list[str]] = []
        prompts: list[bool] = []
        native_arguments: list[str] = []
        native_environment: dict[str, str] = {}
        pane, terminal, pid = "w1:p1", "term-director", 199100
        running = False
        process = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture-start", native_environment)

        def start(host: str, destination: herdr.ExistingPane, prepared: herdr.PreparedAgentEnvironment,
                  kind: str, agent_arguments: list[str], opening: object, timeout_ms: int, *,
                  agent: str, client: herdr.Herdr, configured: member_launch.ConfiguredLaunch) -> herdr.AgentLaunched:
            nonlocal running
            del agent, client, timeout_ms
            attempts.append(agent_arguments)
            self.assertEqual(kind, "codex")
            self.assertIsInstance(opening, herdr.NoOpeningPrompt)
            self.assertNotIn("--remote-control", agent_arguments)
            self.assertEqual(destination, herdr.ExistingPane(pane, terminal))
            self.assertEqual(prepared.directory, self.unit_tree(name))
            self.assertEqual(Path(prepared.env[member_launch.UNIT_LAUNCH_INTENT_ENV]), intent_file)
            claim = cast(dict[str, str], json.loads(opening_file.read_text()))
            self.assertEqual((claim["pane"], claim["terminal"]), (pane, terminal))
            self.assertIn(claim["launch_marker"], agent_arguments)
            native_arguments[:] = member_launch.codex_command(agent_arguments, settings=configured).argv
            native_environment.update(accounts.configured_launch_environment(configured),
                                      HERDR_SESSION=host, HERDR_PANE_ID=pane)
            running = True
            if len(attempts) == 1:
                raise OSError("fixture launch interrupted after starting Codex")
            return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())

        def submit(_pane: str, opening: herdr.OpeningPrompt, at: datetime, _timeout: int) -> herdr.PromptSubmitOutcome:
            prompts.append(opening.may_type)
            if len(prompts) == 1:
                return herdr.PromptNotSubmitted("destination never became ready for input", state="not_sent")
            return herdr.PromptSubmitted(at)

        def foreground(_pane: str) -> pane_launch.CurrentLaunch:
            entry = pane_launch.launch(pane, identity, str(self.unit_tree(name)), native_environment,
                                       native_arguments, kind="codex")
            entry.update(pid=pid, proc_start=process.started)
            return entry

        def activity(_pane: str) -> herdr.PaneRunning | herdr.PaneAtShell:
            return herdr.PaneRunning(("codex",)) if running else herdr.PaneAtShell()

        def reach(_session: str, _kind: str) -> herdr.LiveConversation | herdr.StoppedConversation:
            return herdr.LiveConversation("codex", (pid,)) if running else herdr.StoppedConversation()

        def foreground_process(target: str, claimed_terminal: str) -> herdr.AgentProcessIdentity:
            self.assertEqual((target, claimed_terminal), (pane, terminal))
            self.assertTrue(running)
            return herdr.AgentProcessIdentity(pid, len(attempts))

        def arguments(_pid: int) -> list[str]:
            return native_arguments

        def native(_pid: int, _kind: str = "") -> pane_reader.NativeAgentProcess:
            return process

        command = (name, *(("Write the plan first.",) if brief else ()), "--unit-type", unit_type)
        with patch.dict(os.environ, self.env):
            production = read_production(self.production_name)
        intent_file = add_unit.unit_intent_path(production, name)
        opening_file = add_unit.opening_record(production, name)
        claude_row = None
        if enrolled:
            _ = self.git("worktree", "add", str(self.unit_tree(name)), "-b", f"{name}-worktree")
            _ = unit_config.write(self.unit_tree(name), unit_config.UnitConfig(unit_config.StandbyPlan(), unit_config.NoAppPort(), ()))
            with patch.dict(os.environ, self.env):
                claude_row = staff.ensure("unit", name=name, parent=staff.ReportsTo(production.owner.id),
                                          worktree=staff.PresentWorktree("natedev", self.unit_tree(name)),
                                          runtime_id=fixture_runtime_id("claude-start"), unit_type=unit_type)
            opening_file.parent.mkdir(parents=True, exist_ok=True)
            _ = opening_file.write_text(json.dumps({"session_id": claude_row.current_session, "config_dir": str(home / ".claude2")}))
        roster = self.staff.staff_file.read_bytes()
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(herdr, "start_server"),
              patch.object(herdr, "launch_prepared_agent", side_effect=start),
              patch.object(herdr.Herdr, "open_tab", return_value=pane) as opened,
              patch.object(herdr.Herdr, "command_terminal", return_value=terminal),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value={"terminal_id": terminal}),
              patch.object(herdr.Herdr, "panes", return_value=[{"pane_id": pane, "terminal_id": terminal}]),
              patch.object(herdr.Herdr, "pane_activity", side_effect=activity),
              patch.object(herdr, "codex_processes_for_launch", return_value=[]),
              patch.object(herdr, "read_conversation", side_effect=reach),
              patch.object(herdr.Herdr, "codex_launch", side_effect=foreground),
              patch.object(herdr.Herdr, "pane_agent_process", side_effect=foreground_process),
              patch.object(herdr, "local_process_generation_matches", return_value=True),
              patch.object(herdr.Herdr, "wait_turn_end", return_value=herdr.ObservedAgentState(herdr.AgentStatus.DONE)),
              patch.object(pane_reader, "native_process", side_effect=native),
              patch.object(pane_record, "process_arguments", side_effect=arguments),
              patch.object(herdr.Herdr, "submit_opening_prompt", side_effect=submit)):
            wrong_family = self.cli(*command, "--account", "claude2")
            self.assertIn("not a numbered codex account", wrong_family.stderr)
            self.assertEqual(attempts, [])
            first = self.cli(*command)
            self.assertIn("fixture launch interrupted", first.stderr)
            self.assertEqual(len(attempts), 1)
            saved = intent_file.read_bytes()
            if empty:
                # The start made no conversation and its process ended.
                running = False
                _ = write_registry(self.agent_config, {'roles': {'unit': 'codex:gpt-test:medium'}})
                with patch.object(herdr, "close_agent") as closed:
                    again = self.cli(*command)
                closed.assert_called_once_with(herdr.shared_session(), pane)
                self.assertIn(add_unit.dropped_start(name), again.stdout, again.stderr)
                self.assertIn("destination never became ready", again.stderr)
                self.assertEqual(len(attempts), 2)
                self.assertNotIn("resume", attempts[-1])
                self.assertEqual(opened.call_count, 2)
                self.assertIn("codex:gpt-test:medium", intent_file.read_text())
                return
            if live:
                # The role and the workers account can change before the repeat. The start keeps its settings.
                _ = write_registry(self.agent_config, {'roles': {'unit': 'claude:opus:high'}})
                select_account("codex3")
                with (patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture authority is offline"))):
                    failure = self.cli(*command, "--account", "claude2")
                self.assertIn(f"{name}: the saved start continues on codex2", failure.stdout)
                self.assertEqual(intent_file.read_bytes(), saved)
            else:
                with (patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture authority is offline"))):
                    self.assertIn("fixture authority is offline", self.cli(*command).stderr)
                select_account("codex3")
                changed = self.cli(*command)
                self.assertNotEqual(changed.returncode, 0)
                self.assertEqual(intent_file.read_bytes(), saved)
                self.assertEqual(self.staff.staff_file.read_bytes(), roster)
                self.assertEqual(len(attempts), 1)
                select_account("codex2")
                failure = self.cli(*command)
            self.assertIn("destination never became ready", failure.stderr)
            # A stopped conversation of the saved start resumes in its pane without --resume.
            repeats = 1 if live and unit_type == "merge" else 0
            running = not repeats
            if live and unit_type == "direct":
                select_account("codex2")
                # It also continues when the saved intent is gone.
                drop = ["--production", self.production_name, name, "--drop-launch-intent"]
                dropped = invoke_cli(add_unit, lambda: add_unit.main(drop), drop, self.env, self.checkout, production_state=True)
                self.assertEqual(dropped.returncode, 0, dropped.stderr)
            recovered = self.cli(*command)
            self.assertEqual(recovered.returncode, 0, recovered.stderr)
            self.assertEqual(len(attempts), 1 + repeats)
            if repeats:
                self.assertEqual(attempts[-1][-2:], ["resume", identity])
                select_account("codex2")
            opened.assert_called_once()
            self.assertEqual(prompts, [True, True])
            self.assertFalse(intent_file.exists())
            first_owner = staff.authority_snapshot().by_current_session(identity)
            assert first_owner is not None
            if claude_row is not None:
                self.assertEqual(first_owner.id, claude_row.id)
            if brief:
                select_account("codex2")
                plan = (name, "docs/plans/given.md", "--unit-type", unit_type)
                live_brief = self.cli(*plan)
                self.assertEqual((live_brief.returncode, live_brief.stderr), (
                    2, f"add_unit: {name} still runs its brief. Run agents stop {name}, then repeat this start.\n"))
                running = False
                identity = fixture_runtime_id("codex-plan")
                process = replace(process, identity=pane_reader.EnvironmentThread(identity))
                with patch.object(add_unit, "launch_session", side_effect=RuntimeError("stopped before the launch")):
                    stopped = self.cli(*plan)
                self.assertIn("stopped before the launch", stopped.stderr)
                started = self.cli(*plan)
                self.assertEqual(started.returncode, 0, started.stderr)
                self.assertNotIn("resume", attempts[-1])
                row = staff.authority_snapshot().by_id(first_owner.id)
                assert row is not None
                self.assertEqual(row.current_session, identity)
                return
            running = False
            if live:
                # A new start of the stopped unit refuses before it saves an intent or opens a session.
                roster = self.staff.staff_file.read_bytes()
                again = self.cli(*command)
                self.assertEqual((again.returncode, again.stderr), (
                    2, f"add_unit: {name} is stopped and keeps its conversation. Run agents resume {name}.\n"))
                self.assertEqual((len(attempts), intent_file.exists()), (1 + repeats, False))
                self.assertEqual(self.staff.staff_file.read_bytes(), roster)
            # The role of the live unit names only Claude now. The conversation keeps its program.
            if repeats:
                # An intent of the finished start does not bind this resume to its settings.
                _ = write_registry(self.agent_config, {'roles': {'unit': 'codex:gpt-test:medium'}})
                _ = intent_file.write_bytes(saved)
            resumed = self.cli(*command, "--resume", identity, "--cwd", str(self.unit_tree(name)))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(len(attempts), 2 + repeats)
        self.assertEqual(attempts[-1][-2:], ["resume", identity])
        for operation, launch_arguments in zip(("start", *["resume"] * (1 + repeats)), attempts, strict=True):
            with self.subTest(operation=operation):
                folder = str(self.unit_tree(name).resolve())
                self.assertEqual(launch_arguments[:4], ["--no-daemon", "-C", folder, "-c"])
                self.assertEqual(cast(object, tomllib.loads(launch_arguments[4])), {
                    "projects": {path: {"trust_level": "trusted"}
                                 for path in (folder, str(self.checkout.resolve()))},
                })
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(native_environment["CODEX_HOME"], str(codex))
        self.assertFalse(intent_file.exists())
        owner = staff.authority_snapshot().by_current_session(identity)
        assert owner is not None
        self.assertEqual(owner.id, first_owner.id)
        self.assertEqual((owner.name, owner.home), (name, staff.SessionHome(codex)))
        self.assertEqual((owner.kind, owner.unit_type), ("unit" if live else "test_unit", staff.UnitDetails(unit_type)))
        self.assertEqual(owner.ownership, staff.RecordedOwnership(1, "codex", "natedev"))

    def test_missing_claude_director_set_returns_resolver_error_before_change(self) -> None:
        self.write_agent_config(claude_set=False)
        document = self.doc.read_text()
        head = self.git("rev-parse", "HEAD")
        result = self.cli("alpha", "docs/plans/given.md")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.strip().splitlines(), [
            "add_unit: ERROR: production.director: no configured assigned model. "
            + "Run agents set-model units <model> <effort> to set the model."])
        self.assert_no_launch_change(document, head)

    def test_names_without_table_rows_keep_the_staff_name_across_productions(self) -> None:
        sample_doc = self.doc.with_name("sample-production.md")
        _ = sample_doc.write_text(self.production_doc(), encoding="utf-8")
        _ = self.staff.record_production("sample", sample_doc)
        for production_name, names in ((self.production_name, ("designers", "reviewers", "showrunners", "units")),
                                       ("sample", ("reports", "designers-helper"))):
            for name in names:
                with self.subTest(production=production_name, name=name):
                    request = add_unit.launch_request(argparse.Namespace(
                        production=production_name, name=name, remit="docs/plans/given.md", port=None, timeout=90.0, check=False,
                        resume=None, cwd=None, restart_note=None, session_name=None, host_session=None,
                        probe=False,
                    ))
                    self.assertEqual(request.unit, name)


if __name__ == "__main__":
    _ = unittest.main()

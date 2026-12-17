"""Test row overrides in the private model registry fixture."""
from __future__ import annotations

import io
import json
import os
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import override
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr

from scripts.lib import models_registry, test_models_registry as fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


class RegistryOverrideTests(unittest.TestCase):
    path: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "models.conf"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "CONF_DIR": str(self.path.parent),
            "MODELS_LAUNCH_CONFIGURATION": "", "MODELS_REGISTRY_EDIT_BASE": "",
            "MODELS_CONFIG_TIER_ONLY": "1",
        }))
        _ = os.environ.pop("MODELS_CONFIG_FILE", None)

    def test_shell_assignments_preserve_parsed_values_without_executing_them(self) -> None:
        text = "[fixture]\nrunner = quoted ' value $(exit 9) # comment\nbare\n[empty]\n"
        parsed = models_registry.parse_registry(text)
        _ = self.path.write_text(text)
        result = subprocess.run([
            "bash", "-c", models_registry.configuration_shell(models_registry.edit_base(os.environ))
            + 'printf "%s\\n" "${_models_table_sections[@]}" "${_models_table_keys[@]}" '
            + '"${_models_table_values[@]}"',
        ], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(parsed, {"fixture": {"runner": "quoted ' value $(exit 9)", "bare": ""}, "empty": {}})
        self.assertEqual(result.stdout.splitlines(), [
            "fixture", "fixture", "fixture", "empty", "", "runner", "bare", "",
            "", "quoted ' value $(exit 9)", "", "",
        ])

    def _catalog_sync_environment(self, body: str) -> dict[str, str]:
        root = self.path.parent
        script = root / "scripts/agents/sync_codex_catalog.sh"
        script.parent.mkdir(parents=True)
        _ = script.write_text(body)
        script.chmod(0o755)
        paths = {"CODEX_CONFIG_FILE": root / "codex.toml",
                 "CODEX_MODELS_CACHE_FILE": root / "models.json",
                 "CODEX_CATALOG_SYNC_STATE_FILE": root / "sync-state"}
        for key, path in paths.items():
            _ = path.write_text("fixture")
            os.utime(path, (1, 1) if key == "CODEX_CATALOG_SYNC_STATE_FILE" else (2, 2))
        return {**{key: str(path) for key, path in paths.items()}, "MODELS_CONFIG_TIER_ONLY": "0"}

    @contextmanager
    def _catalog_sync_scope(self, environment: dict[str, str]) -> Generator[None]:
        library = self.path.parent / "scripts/lib/models_registry.py"
        with patch.object(models_registry, "__file__", str(library)), patch.dict(os.environ, environment):
            yield

    def test_fresh_operations_sync_before_reading_and_inherited_or_tier_only_operations_skip_sync(self) -> None:
        root = self.path.parent
        log = root / "sync-log"
        receipt = root / "sync-environment.json"
        sync_environment = self._catalog_sync_environment("#!" + sys.executable + "\n" + '\n'.join([
            "import json, os, sys", "from pathlib import Path",
            "path = Path(sys.argv[2])",
            f"with Path({str(log)!r}).open('a') as output: output.write(str(path) + '\\n')",
            f"Path({str(receipt)!r}).write_text(json.dumps({{key: os.environ[key] for key in "
            + "('HOME', 'CONF_DIR', 'MODELS_CONFIG_TIER_ONLY', 'CODEX_CONFIG_FILE', "
            + "'CODEX_MODELS_CACHE_FILE', 'CODEX_CATALOG_SYNC_STATE_FILE')}))",
            "path.write_text(path.read_text().replace('source=before', 'source=synced'))",
            "Path(os.environ['CODEX_CATALOG_SYNC_STATE_FILE']).touch()",
        ]) + "\n")
        state = Path(sync_environment["CODEX_CATALOG_SYNC_STATE_FILE"])
        config = Path(sync_environment["CODEX_CONFIG_FILE"])
        cache = Path(sync_environment["CODEX_MODELS_CACHE_FILE"])
        original = "[catalog]\nsource=before\n"
        for factory in (models_registry.launch_configuration, models_registry.edit_base):
            for mode in ("missing-state", "new-config", "new-cache", "current-state", "inherited", "tier-only"):
                with self.subTest(factory=factory.__name__, mode=mode):
                    _ = self.path.write_text(original)
                    _ = log.write_text("")
                    state.touch()
                    os.utime(state, (20, 20))
                    os.utime(config, (10, 10))
                    os.utime(cache, (10, 10))
                    if mode == "missing-state":
                        state.unlink()
                    elif mode != "current-state":
                        os.utime(cache if mode == "new-cache" else config, (30, 30))
                    inherited = (models_registry.LaunchModelConfiguration(self.path, original, ())
                                 if factory is models_registry.launch_configuration
                                 else models_registry.RegistryEditBase(self.path, original, ()))
                    synchronize = mode not in ("inherited", "tier-only", "current-state")
                    with self._catalog_sync_scope({**sync_environment,
                        "MODELS_CONFIG_TIER_ONLY": "1" if mode == "tier-only" else "0",
                    }):
                        environment = inherited.environment(os.environ) if mode == "inherited" else dict(os.environ)
                        configuration = factory(environment)
                    self.assertEqual(log.read_text().splitlines(), [str(self.path)] if synchronize else [])
                    self.assertEqual(configuration.path, self.path)
                    self.assertEqual(configuration.text, original.replace("before", "synced") if synchronize else original)
                    self.assertEqual(next(row.value for row in configuration.rows if row.key == "source"),
                                     "synced" if synchronize else "before")

        with self.subTest(mode="call-environment"):
            call_home = root / "call-home"
            call_home.mkdir()
            selected = call_home / "models.conf"
            _ = selected.write_text(original)
            call_paths = {
                "CODEX_CONFIG_FILE": call_home / "config.toml",
                "CODEX_MODELS_CACHE_FILE": call_home / "models.json",
                "CODEX_CATALOG_SYNC_STATE_FILE": call_home / "sync-state",
            }
            for key, path in call_paths.items():
                _ = path.write_text("call")
                os.utime(path, (20, 20) if key == "CODEX_CATALOG_SYNC_STATE_FILE" else (30, 30))
            _ = log.write_text("")
            with self._catalog_sync_scope({**sync_environment, "MODELS_CONFIG_TIER_ONLY": "1"}):
                environment = {**os.environ, "HOME": str(call_home), "CONF_DIR": str(selected.parent),
                               "MODELS_CONFIG_TIER_ONLY": "0",
                               **{key: str(path) for key, path in call_paths.items()}}
                configuration = models_registry.launch_configuration(environment)
            self.assertEqual(log.read_text().splitlines(), [str(selected)])
            self.assertEqual(configuration.path, selected)
            self.assertEqual(configuration.text, original.replace("before", "synced"))
            self.assertEqual(next(row.value for row in configuration.rows if row.key == "source"), "synced")
            self.assertEqual(receipt.read_text(), json.dumps({
                key: environment[key] for key in (
                    "HOME", "CONF_DIR", "MODELS_CONFIG_TIER_ONLY", "CODEX_CONFIG_FILE",
                    "CODEX_MODELS_CACHE_FILE", "CODEX_CATALOG_SYNC_STATE_FILE")}))

    def test_failed_catalog_sync_warns_and_returns_the_current_configuration(self) -> None:
        environment = self._catalog_sync_environment("#!/bin/sh\nexit 9\n")
        original = "# Keep the current configuration.\n[roles]\nworker=codex:gpt-test:high\n"
        _ = self.path.write_text(original)
        for factory in (models_registry.launch_configuration, models_registry.edit_base):
            with self.subTest(factory=factory.__name__), \
                    self._catalog_sync_scope(environment), redirect_stderr(io.StringIO()) as errors:
                configuration = factory(dict(os.environ))
            self.assertEqual(errors.getvalue(),
                             "WARNING: Codex catalog sync failed; using the current model registry.\n")
            self.assertEqual(configuration.path, self.path)
            self.assertEqual(configuration.text, original)

    def test_shell_operations_use_conf_dir_and_explicit_paths_take_precedence(self) -> None:
        self.assert_shell_registry_selection('export CONF_DIR="$2"', self.path, self.path.parent)

    def test_shell_operations_use_unexported_registry_paths_and_explicit_paths_take_precedence(self) -> None:
        selected = self.path.with_name("worker registry.conf")
        _ = fixture.write_registry(self.path, {
            'roles': {'worker.implement': 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'codex:gpt-test:high, claude:opus:xhigh'},
        })
        self.assert_shell_registry_selection('MODELS_CONFIG_FILE="$2"', selected, selected)

    def assert_shell_registry_selection(self, selector: str, selected: Path, argument: Path) -> None:
        _ = fixture.write_registry(selected, {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        other = fixture.write_registry(self.path.parent / "other.conf", {
            'roles': {'worker.implement': 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'codex:gpt-test:high, claude:opus:xhigh'},
        })
        source = Path(models_registry.__file__).parents[1] / "agents/models_config.sh"
        for operation, expected in (("models_launch_configuration; emit", selected),
                                    ("models_registry_edit emit", selected),
                                    ('_models_registry_parse --registry "$3"; emit', other),
                                    ('_models_registry_parse --registry="$3"; emit', other)):
            with self.subTest(operation=operation):
                result = subprocess.run(["bash", "-c", 'source "$1"; ' + selector + '; '
                    + 'emit() { printf "%s\\n" "$MODELS_REGISTRY_PATH"; '
                    + '_models_table_section_values roles; }; ' + operation,
                    "fixture", str(source), str(argument), str(other)],
                    env=os.environ,
                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines()[0], str(expected))
                profile = ("claude:opus:high, codex:gpt-test:high" if expected == selected
                           else "codex:gpt-test:high, claude:opus:high")
                self.assertIn("worker.implement.model=" + profile, result.stdout.splitlines())

    def test_plain_row_overrides_keep_other_default_profiles(self) -> None:
        text = fixture.registry_text({
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        self.assertIn('worker.implement=claude:opus:high, codex:gpt-test:high\n', text)
        self.assertIn('designer=codex:gpt-test:high\n', text)

    def test_path_resolution_uses_the_default_or_the_current_override(self) -> None:
        home = self.path.parent / "live home"
        default = home / ".claude/config/models.conf"
        later = self.path.parent / "later config"
        for configured, expected in (("", default), (str(self.path.parent), self.path),
                                     (str(later), later / "models.conf")):
            with self.subTest(configured=configured), patch.dict(os.environ, {"HOME": str(home), "CONF_DIR": configured}):
                self.assertEqual(models_registry.registry_path(), expected)

    def test_shell_cli_resolves_its_path_without_reading_stdin(self) -> None:
        text = "# Keep this comment.\n[roles]\nworker = codex:gpt-test:high # active family\n[empty]\n"
        for override in (False, True):
            with self.subTest(override=override):
                selected = self.path if override else self.path.parent / ".claude/config/models.conf"
                selected.parent.mkdir(parents=True, exist_ok=True)
                _ = selected.write_text(text)
                environment = {**os.environ, "HOME": str(self.path.parent),
                               "CONF_DIR": str(selected.parent) if override else ""}
                result = subprocess.run(
                    ["python3", str(Path(models_registry.__file__)), "shell", "--launch", "--no-role-projection"], input="not a registry\n",
                    env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                shell = subprocess.run(["bash", "-c", result.stdout +
                                        'printf "%s\\0" "$MODELS_REGISTRY_PATH" "$MODELS_REGISTRY_BASE" '
                                        + '"${_models_table_sections[@]}" "${_models_table_keys[@]}" '
                                        + '"${_models_table_values[@]}"'],
                                       capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(shell.returncode, 0, shell.stderr)
                self.assertEqual(shell.stdout.split("\0")[:-1],
                                 [str(selected), text, "roles", "empty", "roles",
                                  "", "", "worker.model", "", "", "codex:gpt-test:high"])

    def test_python_and_bash_share_the_same_spaced_profile_and_launch_generation(self) -> None:
        original = fixture.registry_text().replace("worker=codex:gpt-test:high, claude:opus:high",
                                                "worker = codex:gpt-test:high, claude:opus:high # active family")
        _ = self.path.write_text(original)
        configuration = models_registry.launch_configuration(os.environ)
        _ = self.path.write_text(original.replace("worker = codex:gpt-test:high, claude:opus:high",
                                            "worker = claude:opus:high, codex:gpt-test:high"))
        environment = configuration.environment(os.environ)
        bash = subprocess.run(["bash", "-c", 'source "$1"; models_launch_configuration; '
                               + 'agents_resolve direct.impl; printf "%s\\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT"',
                               "fixture", str(Path(models_registry.__file__).parents[1] / "agents/models_config.sh")],
                              env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(bash.returncode, 0, bash.stderr)
        settings = models_registry.launch_settings("direct", "impl", configuration=configuration)
        self.assertEqual(bash.stdout.splitlines(), [settings.kind, settings.model, settings.effort])
        self.assertEqual(configuration.text, original)

    def test_cli_agent_limit_uses_the_catalog_captured_before_a_replacement(self) -> None:
        _ = fixture.write_registry(self.path, {'claude.agents': fixture.ExactRows({'opus': 'high'})})
        _ = write_config_fixture(self.path.with_name("cli.conf"), "merge_branch.family=claude\nmerge_branch.claude.model=opus:high")
        configuration = models_registry.launch_snapshot()
        _ = fixture.write_registry(self.path, {'claude.agents': fixture.ExactRows({'sonnet': 'high'})})
        expected = models_registry.LaunchSettings("claude", "opus", "high", "")
        self.assertEqual(models_registry.launch_settings("cli", "merge_branch", configuration=configuration), expected)
        result = subprocess.run(["bash", "-c",
            'source "$1"; agents_resolve_print cli.merge_branch',
            "fixture", str(Path(models_registry.__file__).parents[1] / "agents/models_config.sh")],
            capture_output=True, text=True, env=configuration.environment(os.environ), timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("family=claude agent=opus effort=high", result.stdout)
        with self.assertRaisesRegex(ValueError, "opus.*not allowed"):
            _ = models_registry.launch_settings("cli", "merge_branch")

    def test_exact_role_rows_keep_the_complete_catalog(self) -> None:
        text = fixture.registry_text({'roles': fixture.ExactRows({
            'worker': 'codex:gpt-test:high', 'producer': 'claude:opus:high', 'removed': None})})
        self.assertEqual(models_registry.parse_registry(text)['roles'],
                         {'worker': 'codex:gpt-test:high', 'producer': 'claude:opus:high'})
        self.assertIn('[codex.agents]\n', text)
        self.assertIn('[claude.agents]\n', text)

    def test_exact_empty_roles_remove_the_section(self) -> None:
        text = fixture.registry_text({'roles': fixture.ExactRows({})})
        self.assertNotIn('[roles]', text)
        self.assertIn('[codex.agents]', text)

    def test_updating_a_fixture_keeps_its_explicit_role_scope(self) -> None:
        _ = fixture.write_registry(self.path, {'roles': fixture.ExactRows({'worker': 'codex:gpt-test:high'})})
        _ = fixture.write_registry(self.path, {'roles': {'worker': 'claude:opus:high'}}, update=True)
        self.assertEqual(models_registry.parse_registry(self.path.read_text())['roles'],
                         {'worker': 'claude:opus:high'})

    def test_shell_replacement_uses_the_same_exact_section_semantics(self) -> None:
        result = subprocess.run([
            'bash', '-c', 'source "$1"; write_test_registry "$2" --replace-section roles roles/worker=codex:gpt-test:high',
            'fixture', str(Path(fixture.__file__).with_suffix('.sh')), str(self.path),
        ], capture_output=True, text=True, env={**os.environ, 'MODELS_CONFIG_PUBLISH': '0'}, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.path.read_text(), fixture.registry_text({
            'roles': fixture.ExactRows({'worker': 'codex:gpt-test:high'})}))


if __name__ == '__main__':
    _ = unittest.main()

#!/usr/bin/env python3
"""Shared-registry reads, atomic edits, and isolated Git publication."""
from __future__ import annotations

import configparser
import fcntl
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from collections.abc import Callable
from typing import ClassVar, Literal, cast, final, override
from unittest import mock

from scripts.lib.in_process_test_support import call_main
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib import live_settings, main_push_lock, models_registry, atomic_file, registry_rows  # noqa: E402
from scripts.lib.test_models_registry import ExactRows, registry_text, write_registry  # noqa: E402
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS  # noqa: E402
from scripts.lib.main_push_lock_test_support import publish_after_contender
from scripts.lib.nix_env_test_support import NixFixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.accounts.worker_names import migrated_accounts_state
from scripts.production import staff
from scripts.whoami.account_test_support import write_codex_auth

AGENTS = Path(__file__).resolve().parent
REPO = AGENTS.parents[1]
GIT = shutil.which("git") or "git"
PUBLISH_WAITING_ROWS = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.lib import live_settings
live_settings.publish(Path.cwd(), wait=True)
"""


def publish_waiting_rows() -> None:
    """The work of PUBLISH_WAITING_ROWS in the test process."""
    _ = live_settings.publish(Path.cwd(), wait=True)


def print_publish_pending() -> None:
    """The work of the publish_pending program in the test process.

    A new interpreter reads DEFAULT_PATH from the HOME of its environment, so the call reads it the same way.
    """
    with mock.patch.object(models_registry, "DEFAULT_PATH", Path("~/.claude/config/models.conf").expanduser()):
        print(models_registry.publish_pending(models_registry.registry_path()))


LIVE_REGISTRY = Path.home() / ".claude/config/models.conf"
DEFAULTS = registry_text({
    "assignments": ExactRows({"direct": "codex", "production": "claude"}),
    "direct.codex": ExactRows({"impl": "gpt-a:high", "review": "gpt-a:high"}),
    "direct.options": {"codex_service_tier": "default"},
    "production.claude": {"director": "opus:high"},
    "codex.agents": ExactRows({"gpt-a": "low,high,max", "gpt-b": "low,high,max"}),
})


def require_isolated_registry(environment: dict[str, str]) -> None:
    configured = models_registry.registry_path(environment).resolve()
    if configured == LIVE_REGISTRY.resolve() and environment.get("MODELS_CONFIG_PUBLISH") != "0":
        raise AssertionError(f"test refused to publish the live registry: {configured}; set MODELS_CONFIG_PUBLISH=0")


def prepare_catalog(root: Path, environment: dict[str, str]) -> None:
    binaries = root / "catalog-bin"
    binaries.mkdir()
    claude = binaries / "claude"
    _ = claude.write_text("#!/bin/sh\nprintf '%s\\n' 'Usage: claude --help'\n")
    claude.chmod(0o755)
    environment["PATH"] = str(binaries) + os.pathsep + environment["PATH"]
    _ = Path(environment["CODEX_CONFIG_FILE"]).write_text('model = "gpt-a"\n')
    _ = Path(environment["CODEX_MODELS_CACHE_FILE"]).write_text(
        '{"models":[{"slug":"gpt-a","visibility":"list",'
        + '"supported_reasoning_levels":[{"effort":"high"},{"effort":"xhigh"}]},'
        + '{"slug":"gpt-new","visibility":"list","supported_reasoning_levels":[{"effort":"high"}]}]}')


@final
class RegistrySafetyTests(unittest.TestCase):
    def test_a_live_registry_target_is_refused_before_a_test_can_spawn_a_writer(self) -> None:
        environment = {"CONF_DIR": str(LIVE_REGISTRY.parent), "MODELS_CONFIG_PUBLISH": "1"}
        with self.assertRaisesRegex(AssertionError, "test refused to publish the live registry"):
            require_isolated_registry(environment)
        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "models.conf"
            link.symlink_to(LIVE_REGISTRY)
            environment["CONF_DIR"] = str(link.parent)
            with self.assertRaisesRegex(AssertionError, "MODELS_CONFIG_PUBLISH=0"):
                require_isolated_registry(environment)
        environment["MODELS_CONFIG_PUBLISH"] = "0"
        require_isolated_registry(environment)


class RegistryFixture(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    registry: Path = Path()
    command_directory: Path = REPO
    environment: dict[str, str] = {}

    def set_up_registry(self, relative_path: str, *, publishing: bool = False) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="agents-registry-")))
        self.home = self.root / "home"
        self.home.mkdir()
        self.registry = self.root / relative_path
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        _ = write_registry(self.registry, base_text=DEFAULTS)
        self.environment = {**os.environ, **interpreter_cache_environment(self.root / "cache"), "HOME": str(self.home),
                            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "CONF_DIR": str(self.registry.parent),
                            "MODELS_CONFIG_PUBLISH": "1" if publishing else "0",
                            "MODELS_CONFIG_TIER_ONLY": "1", "CODEX_CONFIG_FILE": str(self.root / "codex.toml"),
                            "CODEX_MODELS_CACHE_FILE": str(self.root / "models.json"),
                            "CODEX_CATALOG_SYNC_STATE_FILE": str(self.root / "catalog-state"),
                            "PYTHONPATH": str(REPO / "scripts/lib/python_startup"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Registry Test",
                            "GIT_AUTHOR_EMAIL": "registry@example.invalid", "GIT_COMMITTER_NAME": "Registry Test",
                            "GIT_COMMITTER_EMAIL": "registry@example.invalid"}
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG", "GIT_CONFIG_COUNT"):
            _ = self.environment.pop(key, None)

    def command(self, *arguments: str, cwd: Path | None = None,
                input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        self.assert_isolated_registry()
        return subprocess.run(arguments, cwd=cwd or self.command_directory, env=self.environment, text=True,
                              input=input_text, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def in_process(self, main: Callable[[], object]) -> subprocess.CompletedProcess[str]:
        """Run the work of a `python -c` program in the test process, with the folder and environment of command."""
        self.assert_isolated_registry()
        return call_main(main, ["-c", str(REPO)], env=self.environment, cwd=self.command_directory)

    def assert_isolated_registry(self) -> None:
        require_isolated_registry(self.environment)
        configured = models_registry.registry_path(self.environment).resolve()
        self.assertTrue(configured.is_relative_to(self.root), "registry fixture escaped its temporary folder")

    def bash(self, operation: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.command("bash", "-c", 'source "$1"; shift; ' + operation,
                            "registry-test", str(AGENTS / "models_config.sh"), *arguments)

    def value(self, section: str, key: str) -> str:
        parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
        _ = parser.read(self.registry)
        return parser[section][key]

    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


@final
class CliPublicationTests(RegistryFixture):
    cli: Path = Path()

    @override
    def setUp(self) -> None:
        self.set_up_registry("home/.claude/config/models.conf", publishing=True)
        checkout = self.registry.parents[1]
        self.command_directory = checkout
        self.cli = self.registry.with_name("cli.conf")
        _ = write_registry(self.registry, {"assignments": {"cli": "codex"}}, update=True)
        _ = write_config_fixture(self.cli,
            "merge_branch.codex.model=gpt-a:high\ninteractive.codex.model=gpt-a:high\n"
            + "merge_branch.claude.model=sonnet:high\ninteractive.claude.model=opus:high")
        _ = write_config_fixture(self.registry.with_name("live_settings.conf"))
        ssh = self.root / "ssh"
        _ = ssh.write_text("#!/bin/sh\nprintf 'rc=0\\n'\n")
        ssh.chmod(0o755)
        self.environment.update(ZONE_SSH=str(ssh), ZONE_STATE=str(self.root / "zone.json"),
                                XDG_STATE_HOME=str(self.root / "state"))
        remote = self.root / "origin.git"
        self.assert_ok(self.command(GIT, "init", "-q", "--bare", "--initial-branch=main", str(remote)))
        self.assert_ok(self.command(GIT, "init", "-q", "--initial-branch=main"))
        self.assert_ok(self.command(GIT, "add", "config"))
        self.assert_ok(self.command(GIT, "commit", "-qm", "fixture"))
        self.assert_ok(self.command(GIT, "remote", "add", "origin", str(remote)))
        self.assert_ok(self.command(GIT, "push", "-qu", "origin", "main"))

    def default_models(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.command("bash", str(AGENTS / "default_models.sh"), *arguments)

    def committed(self, path: str, *, started: bool = False) -> str:
        """Return the file on origin/main after the next merge or the notes timer publishes the waiting rows.

        With started, a new interpreter runs PUBLISH_WAITING_ROWS; otherwise the test process publishes.
        """
        published = (self.command(sys.executable, "-c", PUBLISH_WAITING_ROWS, str(REPO)) if started
                     else self.in_process(publish_waiting_rows))
        self.assert_ok(published)
        result = self.command(GIT, "show", f"origin/main:{path}")
        self.assert_ok(result)
        return result.stdout

    def test_one_cli_model_and_family_switch_write_their_own_files(self) -> None:
        registry = self.registry.read_bytes()
        result = self.default_models("cli.merge_branch", "sonnet")
        self.assert_ok(result)
        self.assertIn("cli.merge_branch.claude.model — dormant", result.stdout)
        self.assertIn("task=cli.merge_branch family=claude agent=sonnet effort= active=no", result.stdout)
        cli = self.committed("config/cli.conf", started=True)
        self.assertIn("merge_branch.claude.model=sonnet\n", cli)
        self.assertEqual(self.registry.read_bytes(), registry)
        self.assert_ok(self.default_models("cli", "claude"))
        self.assertEqual(self.committed("config/cli.conf"), cli)
        self.assertEqual(self.committed("config/models.conf").encode(), registry.replace(b"cli=codex", b"cli=claude"))

    def test_tune_refuses_an_unknown_cli_agent_before_writing(self) -> None:
        original = self.cli.read_text()
        result = self.command(sys.executable, str(REPO / "scripts/lib/tune.py"),
                              "cli", "merge_branch.claude.model", "unknown-fixture-agent",
                              "--why", "Check the fixture limit", "--user-words", "Fixture approval")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("cli.merge_branch.claude.model", result.stderr)
        self.assertIn("not allowed", result.stderr)
        self.assertEqual(self.cli.read_text(), original)
        self.assertEqual(self.committed("config/cli.conf"), original)

    def test_global_model_replacement_validates_both_files_before_writing(self) -> None:
        original = self.cli.read_text()
        invalid = original.replace("# agent: codex", "# one of: gpt-a:high", 1)
        _ = self.cli.write_text(invalid)
        registry = self.registry.read_bytes()
        result = self.default_models("gpt-b")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("merge_branch.codex.model", result.stderr)
        self.assertEqual(self.registry.read_bytes(), registry)
        self.assertEqual(self.cli.read_text(), invalid)
        result = self.default_models("cli.merge_branch", "gpt-b:high\u2028extra")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.registry.read_bytes(), registry)
        self.assertEqual(self.cli.read_text(), invalid)
        _ = self.cli.write_text(original)
        self.assert_ok(self.default_models("gpt-b"))
        self.assertIn("impl=gpt-b:high", self.committed("config/models.conf"))
        self.assertIn("merge_branch.codex.model=gpt-b:high", self.committed("config/cli.conf"))
        self.assertIn("interactive.codex.model=gpt-b:high", self.committed("config/cli.conf"))

    def test_retry_after_a_refused_cli_save_keeps_the_published_registry_rows(self) -> None:
        original = self.cli.read_text()
        binary = self.root / "git"
        _ = binary.write_text("""#!/bin/bash
set -eu
"$TEST_REAL_GIT" "$@"
for argument do
    if [[ "$argument" == push && ! -e "$TEST_RACE_MARK" ]]; then
        awk '!changed && $0 == "# agent: codex" { $0 = "# one of: gpt-a:high"; changed = 1 } { print }' \
            "$TEST_CLI" > "$TEST_CLI.race"
        mv "$TEST_CLI.race" "$TEST_CLI"
        touch "$TEST_RACE_MARK"
        break
    fi
done
""")
        binary.chmod(0o755)
        self.environment.update(TEST_REAL_GIT=GIT, TEST_CLI=str(self.cli), TEST_RACE_MARK=str(self.root / "race"),
                                PATH=str(self.root) + os.pathsep + self.environment["PATH"])
        first = self.default_models("gpt-b")
        self.assertNotEqual(first.returncode, 0, first.stdout)
        self.assertIn("Saved models.conf rows:\n[direct.codex] impl", first.stderr)
        self.assertIn("merge_branch.codex.model", first.stderr)
        self.assertEqual(self.committed("config/cli.conf"), original)
        self.assertIn("impl=gpt-b:high", self.committed("config/models.conf"))
        _ = self.cli.write_text(original)
        self.assert_ok(self.default_models("gpt-b"))
        self.assertIn("merge_branch.codex.model=gpt-b:high", self.committed("config/cli.conf"))
        commits = self.command(GIT, "log", "--format=%s", "--", "config/models.conf")
        self.assert_ok(commits)
        self.assertEqual(len(commits.stdout.splitlines()), 2)

    def test_service_tiers_publish_by_task_function_and_all_functions(self) -> None:
        original = self.cli.read_text()
        self.assert_ok(self.default_models("cli.merge_branch", "pace"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=pace", cli)
        self.assertNotIn("interactive.codex.service_tier", cli)
        self.assert_ok(self.default_models("cli", "flex"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=flex", cli)
        self.assertIn("interactive.codex.service_tier=flex", cli)
        self.assert_ok(self.default_models("cli.merge_branch", "inherit"))
        self.assertNotIn("merge_branch.codex.service_tier", self.committed("config/cli.conf"))
        self.assert_ok(self.default_models("fast"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=fast", cli)
        self.assertIn("interactive.codex.service_tier=fast", cli)
        self.assertIn("codex_service_tier=fast", self.committed("config/models.conf"))
        self.assert_ok(self.default_models("inherit"))
        self.assertEqual(self.committed("config/cli.conf"), original)
        self.assertNotIn("[cli.options]", self.committed("config/models.conf"))

    def migrate_default_models_fixture(self, *, cli_family: str | None = "codex",
                                       interactive_family: str | None = None,
                                       merge_family: str | None = None) -> models_registry.ConfigurationPair:
        _ = write_registry(self.registry, {
            "assignments": {"design_roles": "codex", "cli": cli_family,
                            "cli.interactive": interactive_family, "cli.merge_branch": merge_family},
            "producer_defaults": {"model": "claude:opus:high"},
            "design_roles.codex": {"designer": "gpt-a:high", "reviewer": "gpt-a:high"},
            "direct.codex": {"test": "gpt-a:high", "fix": "gpt-a:high"},
        }, replace_sections=("cli.claude", "cli.codex"), update=True)
        before = models_registry.ConfigurationPair(self.registry.read_text(), self.cli.read_text())
        candidate = models_registry._role_migration_candidate(before)  # pyright: ignore[reportPrivateUsage]
        self.assertNotIn("[assignments]", candidate.models)
        _ = self.registry.write_text(candidate.models)
        _ = self.cli.write_text(candidate.cli)
        self.assert_ok(self.command(GIT, "commit", "-qam", "Migrate the fixture"))
        self.assert_ok(self.command(GIT, "push", "-q"))
        return candidate

    def test_approved_cli_keeps_all_families_if_a_target_pair_is_invalid(self) -> None:
        candidate = self.migrate_default_models_fixture()
        cli = candidate.cli.replace("interactive.claude.model=opus:high", "interactive.claude.model=opus:invalid")
        self.assertNotEqual(cli, candidate.cli)
        _ = self.cli.write_text(cli)
        result = self.default_models("cli", "claude")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("effort 'invalid'", result.stderr)
        self.assertEqual(self.cli.read_text(), cli)
        self.assertEqual(self.registry.read_text(), candidate.models)

    def test_approved_cli_keeps_all_families_if_a_host_model_is_invalid(self) -> None:
        _ = self.cli.write_text(self.cli.read_text() + "\ninteractive.claude.model.fixture=opus:invalid\n")
        candidate = self.migrate_default_models_fixture()
        self.assertIn("interactive.claude.model.fixture=opus:invalid", candidate.cli)
        result = self.default_models("cli", "claude")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("effort 'invalid'", result.stderr)
        self.assertEqual(self.cli.read_text(), candidate.cli)
        self.assertEqual(self.registry.read_text(), candidate.models)

    def test_approved_cli_reports_that_hand_made_keeps_claude(self) -> None:
        _ = self.cli.write_text(self.cli.read_text() + "\nhand_made.claude.model=opus:high\n")
        _ = self.migrate_default_models_fixture(cli_family="claude")
        result = self.default_models("cli", "codex")
        self.assert_ok(result)
        self.assertIn("# kept cli.hand_made on claude: no codex pair for cli.hand_made", result.stdout)
        self.assertIn("hand_made.family=claude", self.cli.read_text())

    def test_default_models_edits_the_migrated_cli_without_assignments(self) -> None:
        candidate = self.migrate_default_models_fixture()
        result = self.default_models("cli.interactive", "fast")
        self.assert_ok(result)
        self.assertIn("task=cli.interactive family=codex agent=gpt-a effort=high active=yes tier=fast", result.stdout)
        cli_with_tier = self.committed("config/cli.conf")
        self.assertIn("interactive.codex.service_tier=fast\n", cli_with_tier)

        result = self.default_models("cli", "claude")
        self.assert_ok(result)
        self.assertIn("task=cli.interactive family=claude agent=opus effort=high active=yes tier=-", result.stdout)
        expected = cli_with_tier.replace("\ninteractive.family=codex\n", "\ninteractive.family=claude\n")
        expected = expected.replace("\nmerge_branch.family=codex\n", "\nmerge_branch.family=claude\n")
        self.assertEqual(self.committed("config/cli.conf"), expected)
        self.assertEqual(self.committed("config/models.conf"), candidate.models)
        self.assertEqual(self.registry.read_text(), candidate.models)

        result = self.default_models("cli", "gpt-b")
        self.assert_ok(result)
        self.assertIn("task=cli.interactive family=codex agent=gpt-b effort=high active=yes tier=fast", result.stdout)
        self.assert_ok(self.default_models("claude"))
        cli = self.committed("config/cli.conf")
        self.assertIn("\ninteractive.family=claude\n", cli)
        self.assertIn("\nmerge_branch.family=claude\n", cli)
        self.assert_ok(self.default_models("flex"))
        cli = self.committed("config/cli.conf")
        self.assertIn("interactive.codex.service_tier=flex\n", cli)
        self.assertIn("merge_branch.codex.service_tier=flex\n", cli)
        sections = registry_rows.parse_registry(self.committed("config/models.conf"))
        self.assertEqual(sections["service_tiers"]["worker"], "flex")

    def test_default_models_cli_sweeps_switch_exact_task_families(self) -> None:
        candidate = self.migrate_default_models_fixture(merge_family="claude")
        self.assertIn("\nmerge_branch.family=claude\n", candidate.cli)
        for arguments in (("cli", "gpt-b"), ("codex",)):
            with self.subTest(arguments=arguments):
                self.assert_ok(self.default_models("claude"))
                self.assert_ok(self.default_models(*arguments))
                cli = self.committed("config/cli.conf")
                self.assertIn("\nmerge_branch.family=codex\n", cli)
                result = self.default_models("cli")
                self.assert_ok(result)
                self.assertIn("task=cli.merge_branch family=codex agent=gpt-b effort=high active=yes", result.stdout)

    def test_default_models_model_sweep_keeps_migrated_director_profiles(self) -> None:
        _ = self.migrate_default_models_fixture()
        result = self.default_models("gpt-b")
        self.assert_ok(result)
        self.assertIn("task=production.director family=claude agent=opus effort=high", result.stdout)
        self.assertIn("task=production.showrunner family=claude agent=opus effort=high", result.stdout)
        self.assertIn("task=direct.impl family=codex agent=gpt-b effort=high", result.stdout)
        self.assertEqual(self.value("roles", "unit"), "claude:opus:high")
        self.assertEqual(self.value("roles", "showrunner"), "claude:opus:high")
        self.assertEqual(self.value("roles", "designer"), "codex:gpt-b:high")
        self.assertEqual(self.value("roles", "design_reviewer"), "codex:gpt-b:high")

    def test_default_models_cli_family_edit_keeps_the_mac_override(self) -> None:
        _ = self.cli.write_text(self.cli.read_text() + "\n# one of: claude, codex\nfamily.mac=codex\n")
        candidate = self.migrate_default_models_fixture()
        receipt = "main: waiting; the next merge or the notes timer adds this row"
        changed = self.default_models("cli", "claude")
        self.assert_ok(changed)
        self.assertIn(receipt, changed.stdout)
        unchanged = self.default_models("cli", "claude")
        self.assert_ok(unchanged)
        self.assertNotIn(receipt, unchanged.stdout)
        cli = self.committed("config/cli.conf")
        expected = candidate.cli.replace("\ninteractive.family=codex\n", "\ninteractive.family=claude\n")
        expected = expected.replace("\nmerge_branch.family=codex\n", "\nmerge_branch.family=claude\n")
        self.assertEqual(cli, expected)
        self.assertIn("\ninteractive.family.mac=codex\n", cli)
        self.assertIn("\nmerge_branch.family.mac=codex\n", cli)
        configuration = models_registry.LaunchModelConfiguration(
            self.registry, candidate.models, registry_rows.configuration_rows(candidate.models),
            models_registry.CliConfiguration(self.cli, cli))
        self.assertEqual(models_registry.cli_family("interactive", configuration, host_name="mac"), "codex")
        self.assertEqual(models_registry.cli_family("interactive", configuration, host_name="natedev"), "claude")

    def test_default_models_skills_lists_the_migrated_cli(self) -> None:
        _ = self.migrate_default_models_fixture()
        result = self.default_models("skills")
        self.assert_ok(result)
        self.assertEqual(result.stdout.splitlines().count("cli"), 1)

    def test_default_models_keeps_the_ordinary_unit_profile_on_claude(self) -> None:
        candidate = self.migrate_default_models_fixture()
        for arguments in (("production", "gpt-b"), ("production.director", "gpt-b:high")):
            with self.subTest(arguments=arguments):
                result = self.default_models(*arguments)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stderr, "ERROR: units and showrunners start only on Claude until the pilot ends\n")
                self.assertEqual(self.registry.read_text(), candidate.models)

    def test_default_models_sweeps_use_task_only_cli_families(self) -> None:
        candidate = self.migrate_default_models_fixture(
            cli_family=None, interactive_family="claude", merge_family="claude")
        self.assertNotIn("\nfamily=", candidate.cli)

        self.assert_ok(self.default_models("fast"))
        cli = self.committed("config/cli.conf")
        self.assertIn("\ninteractive.codex.service_tier=fast\n", cli)
        self.assertIn("\nmerge_branch.codex.service_tier=fast\n", cli)

        for arguments in (("codex",), ("cli", "gpt-b")):
            with self.subTest(arguments=arguments):
                self.assert_ok(self.default_models("claude"))
                result = self.default_models(*arguments)
                self.assert_ok(result)
                cli = self.committed("config/cli.conf")
                self.assertIn("\ninteractive.family=codex\n", cli)
                self.assertIn("\nmerge_branch.family=codex\n", cli)
                self.assertNotIn("\nfamily=", cli)
        self.assertIn("\nmerge_branch.codex.model=gpt-b:high\n", cli)

    def test_default_models_updates_explicit_and_inherited_cli_family_rows(self) -> None:
        candidate = self.migrate_default_models_fixture(merge_family="codex")
        self.assertIn("\ninteractive.family=codex\n", candidate.cli)
        self.assertIn("\nmerge_branch.family=codex\n", candidate.cli)
        result = self.default_models("cli", "claude")
        self.assert_ok(result)
        self.assertIn("task=cli.interactive family=claude agent=opus effort=high active=yes", result.stdout)
        self.assertIn("task=cli.merge_branch family=claude agent=sonnet effort=high active=yes", result.stdout)
        self.assertIn("\nmerge_branch.family=claude\n", self.committed("config/cli.conf"))

    def test_default_models_family_sweep_reports_retained_directors(self) -> None:
        _ = self.migrate_default_models_fixture()
        result = self.default_models("codex")
        self.assert_ok(result)
        for key in ("unit", "showrunner"):
            self.assertIn(f"# kept [roles] {key} on claude:", result.stdout)
            self.assertEqual(self.value("roles", key), "claude:opus:high")


@final
class RoleMigrationPublicationTests(NixFixture):
    def run_fixture(self, cwd: Path, environment: dict[str, str], *command: str,
                    exit_code: int = 0) -> str:
        result = subprocess.run(command, cwd=cwd, env=environment, capture_output=True, text=True,
                                check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return result.stdout

    def observe_cli(self, environment: dict[str, str]) -> tuple[list[str], list[str]]:
        launches: list[list[str]] = []
        for arguments in ((), ("merge_branch", "fixture")):
            captured = self.run_fixture(self.work, environment, "bash", str(REPO / "scripts/cli_agent/cli_agent.sh"), *arguments)
            command = cast(list[str], json.loads(captured.splitlines()[-1]))
            if command[0] == "claude":
                index = command.index("--session-id")
                del command[index:index + 2]
            launches.append(command)
        return launches[0], launches[1]

    def test_role_migration_retries_keep_both_cli_tasks_on_a_complete_pair(self) -> None:
        login = "migration-fixture@example.invalid"
        claude_login = "migration-claude-fixture@example.invalid"
        notes = self.root / "notes"
        notes.mkdir()
        _ = (notes / "codex1.md").write_text(f"---\nlogin: {login}\n---\n")
        _ = (notes / "claude1.md").write_text(f"---\nlogin: {claude_login}\n---\n")
        workers = self.home / ".codex1"
        workers.mkdir()
        write_codex_auth(workers, login)
        selection = migrated_accounts_state(self.home).file
        selection.parent.mkdir(parents=True, exist_ok=True)
        _ = selection.write_text('{"workers":"codex1"}')
        _ = selection.with_name("groups.json").write_text('{"showrunners":"claude1","units":"claude1"}')
        claude = self.home / ".claude1"
        claude.mkdir()
        _ = (claude / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": claude_login}}))
        _ = (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": claude_login}}))
        for family in ("claude", "codex"):
            self.script(self.bin / family, f"import json, sys\nprint(json.dumps([{family!r}, *sys.argv[1:]]))\n")
        start = '''
import os, signal, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from scripts.lib import land_main, models_registry, waiting_rows
from scripts.production import staff
repo = Path.cwd()
proof_file = sys.argv[2]
stage = sys.argv[3]
original_push = land_main.push_to_origin
original_write = waiting_rows.write_text_atomic

def stop():
    os.kill(os.getpid(), signal.SIGKILL)

def push(repo, refspec, run_push):
    if stage == 'before-push':
        stop()
    result = original_push(repo, refspec, run_push)
    if stage == 'after-push':
        stop()
    return result

def write(path, text, **options):
    original_write(path, text, **options)
    if stage == 'between-files' and path in (repo / models_registry.REGISTRY_PATH, repo / models_registry.CLI_PATH):
        stop()

def local_staff():
    if stage == 'refuse-preview':
        raise ValueError('fixture cannot verify the current staff')
    return staff.StaffSnapshot(())

with (patch.object(land_main, 'push_to_origin', push), patch.object(waiting_rows, 'write_text_atomic', write),
      patch.object(staff, 'local_snapshot', local_staff)):
    sys.argv[1:] = ['migration-publish', '--migration-id', 'fixture-migration', '--migration-proof', proof_file]
    raise SystemExit(models_registry.main())
'''
        read_pair = '''
import json, sys
sys.path.insert(0, sys.argv[1])
from scripts.lib import models_registry
config = models_registry.launch_snapshot()
print(json.dumps(models_registry.ConfigurationPair(config.text, config.cli.text).hashes))
'''
        for stage in ("before-push", "after-push", "between-files"):
            with self.subTest(stage=stage):
                checkout = self.root / stage
                config = checkout / "config"
                _ = shutil.copytree(Path(self.env["CONF_DIR"]), config)
                registry = config / "models.conf"
                _ = write_registry(registry, {"assignments": {"cli": "codex", "cli.interactive": "claude",
                    "direct.review": "claude"},
                    "direct.claude": {"impl": "opus:high", "test": "opus:high", "fix": "opus:high", "review": "opus:xhigh"},
                    "cli.options": {"codex_service_tier.merge_branch": "fast"},
                    "direct.options": {"codex_service_tier": "flex", "codex_service_tier.impl": "fast"},
                    "codex.agents": {"gpt-fixture": "high"}}, update=True)
                catalog = models_registry.parse_registry(registry.read_text())
                cache = checkout / "models_cache.json"
                _ = cache.write_text(json.dumps({"models": [
                    {"slug": slug, "visibility": "list"} for slug in catalog["codex.families"].values()]}))
                _ = write_config_fixture(config / "cli.conf", """\
interactive.claude.model=opus:high
merge_branch.codex.model=gpt-fixture:high
# one of: default, flex, fast
merge_branch.codex.service_tier=fast
""")
                environment = {**self.env, "CONF_DIR": str(config), "MODELS_CONFIG_FILE": str(registry),
                    "CODEX_MODELS_CACHE_FILE": str(cache),
                    "AGENT_NOTES_DIR": str(notes), "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_CONFIG_PUBLISH": "0",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": login,
                    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": login}
                remote = self.root / f"{stage}.git"
                _ = self.run_fixture(checkout, environment, GIT, "init", "-q", "--bare", "--initial-branch=main", str(remote))
                _ = self.run_fixture(checkout, environment, GIT, "init", "-q", "--initial-branch=main")
                unrelated = checkout / "unrelated"
                _ = unrelated.write_text("base\n")
                _ = self.run_fixture(checkout, environment, GIT, "add", "config/models.conf", "config/cli.conf", "unrelated")
                _ = self.run_fixture(checkout, environment, GIT, "commit", "-qm", "fixture")
                _ = self.run_fixture(checkout, environment, GIT, "remote", "add", "origin", str(remote))
                _ = self.run_fixture(checkout, environment, GIT, "push", "-qu", "origin", "main")
                _ = unrelated.write_text("staged draft\n")
                _ = self.run_fixture(checkout, environment, GIT, "add", "unrelated")
                _ = unrelated.write_text("working draft\n")
                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()))):
                    preview = models_registry.preview_role_migration(checkout, publication=True)
                self.assertIn("+[roles]", preview.diffs[models_registry.REGISTRY_PATH])
                candidate = registry_rows.parse_registry(preview.after.models)
                self.assertEqual(candidate["service_tiers"]["worker.implement"], "fast")
                self.assertEqual(candidate["roles"]["producer"], "claude:fable:high, codex:astra:medium")
                self.assertEqual(candidate["roles"]["showrunner"], "claude:opus:high, codex:sol:high")
                self.assertIn("+interactive.family=claude", preview.diffs[models_registry.CLI_PATH])
                self.assertEqual(preview.selections["worker.implement"].tier, "fast")
                self.assertEqual(preview.selections["worker.test"].tier, "flex")
                self.assertIsInstance(preview.selections["worker.review"].profile.effort, models_registry.NativeDefaultEffort)
                proof_file = checkout / "migration-proof.json"
                models_hash, cli_hash = preview.after.hashes
                _ = proof_file.write_text(json.dumps([{
                    "host": host, "reader_revision": preview.parent, "models_hash": models_hash, "cli_hash": cli_hash,
                    "checks": sorted(models_registry.MIGRATION_HOST_CHECKS),
                } for host in ("fixture-east", "fixture-west")]))
                invoke = (sys.executable, "-c", start, str(REPO), str(proof_file))
                baseline = self.observe_cli(environment)
                self.assertEqual(baseline[0][0], "claude")
                self.assertIn("opus", baseline[0])
                self.assertIn("high", baseline[0])
                self.assertEqual(baseline[1][0], "codex")
                self.assertIn("gpt-fixture", baseline[1])
                self.assertIn('model_reasoning_effort="high"', baseline[1])
                self.assertIn('service_tier="fast"', baseline[1])
                _ = self.run_fixture(checkout, environment, *invoke, stage, exit_code=-signal.SIGKILL)
                if stage == "after-push":
                    # A journal with a published commit must still run the preview.
                    result = subprocess.run((*invoke, "refuse-preview"), cwd=checkout, env=environment,
                                            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("fixture cannot verify the current staff", result.stderr)
                hashes = cast(list[str], json.loads(self.run_fixture(
                    checkout, environment, sys.executable, "-c", read_pair, str(REPO))))
                self.assertIn(hashes, [list(preview.before.hashes), list(preview.after.hashes)])
                self.assertEqual(self.observe_cli(environment), baseline)
                commit = self.run_fixture(checkout, environment, *invoke, "retry").strip()
                self.assertEqual(self.run_fixture(checkout, environment, GIT, "rev-parse", "HEAD").strip(), commit)
                self.assertEqual(self.run_fixture(checkout, environment, *invoke, "retry").strip(), commit)
                for path, text in ((models_registry.REGISTRY_PATH, preview.after.models),
                                   (models_registry.CLI_PATH, preview.after.cli)):
                    self.assertEqual((checkout / path).read_text(), text)
                    self.assertEqual(self.run_fixture(checkout, environment, GIT, "show", f"origin/main:{path}"), text)
                self.assertEqual(self.run_fixture(checkout, environment, GIT, "rev-list", "--count",
                                                  f"{preview.parent}..origin/main").strip(), "1")
                self.assertEqual(self.run_fixture(checkout, environment, GIT, "show", ":unrelated"), "staged draft\n")
                self.assertEqual(unrelated.read_text(), "working draft\n")
                self.assertEqual(self.observe_cli(environment), baseline)
                if stage == "between-files":
                    dec8 = "[roles]\nworker.test.model=codex:sol:high\n"
                    for before, stale in (
                        (preview.before.models, preview.before.models.replace("cli.interactive=claude", "cli.interactive=codex", 1)),
                        (dec8, dec8.replace("codex:sol:high", "claude:opus:high")),
                    ):
                        self.assertNotEqual(stale, before)
                        with (mock.patch.dict(os.environ, environment, clear=True),
                              self.assertRaisesRegex(ValueError, "role configuration changed during this edit")):
                            _ = models_registry.store_registry(registry, before, stale, "Fixture stale editor")
                    self.assertEqual(registry.read_text(), preview.after.models)
                    self.assertEqual((config / "cli.conf").read_text(), preview.after.cli)


@final
class SharedRegistryTests(RegistryFixture):
    @override
    def setUp(self) -> None:
        self.set_up_registry("models.conf")

    def test_store_reports_its_published_configuration_after_a_peer_replaces_the_file(self) -> None:
        before = self.root / "before"
        after = self.root / "after"
        _ = before.write_text(DEFAULTS)
        published = DEFAULTS.replace("impl=gpt-a:high", "impl=gpt-b:max")
        peer = published.replace("impl=gpt-b:max", "impl=gpt-a:low")
        _ = after.write_text(published)
        store = models_registry.store_registry

        def store_then_peer_write(registry: Path, before: str, after: str, description: str, *,
                                  additive_catalog: bool = False) -> str:
            # The real writer releases its lock before the peer writes.
            result = store(registry, before, after, description, additive_catalog=additive_catalog)
            _ = self.registry.write_text(peer)
            return result

        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), redirect_stdout(output),
              mock.patch.object(models_registry, "store_registry", side_effect=store_then_peer_write),
              mock.patch.object(sys, "argv", ["models_registry.py", "store", "--registry", str(self.registry),
                                             "--before", str(before), "--after", str(after)])):
            self.assertEqual(models_registry.main(), 0)
        shell = self.command("bash", "-c", output.getvalue() +
                             'printf "%s\\0" "$MODELS_REGISTRY_BASE" "${_models_table_values[@]}"')
        self.assert_ok(shell)
        reported = shell.stdout.split("\0")
        self.assertEqual(reported[0], published)
        self.assertIn("gpt-b:max", reported[1:])
        self.assertNotIn("gpt-a:low", reported[1:])
        self.assertEqual(self.registry.read_text(), peer)

    def test_shell_setters_do_not_replay_an_intermediate_unrelated_row(self) -> None:
        hook = self.root / "read-hook"
        hook.mkdir()
        _ = (hook / "sitecustomize.py").write_text('''import os
from pathlib import Path
from scripts.lib import conf_reads
read_text = conf_reads.read_text
def read_then_edit(path, *arguments, **keywords):
    text = read_text(path, *arguments, **keywords)
    path = Path(path)
    if path == Path(os.environ["CONF_DIR"]) / "models.conf" and "note=original" in text:
        peer = path.with_suffix(".peer")
        peer.write_text(text.replace("note=original", "note=intermediate"))
        peer.replace(path)
    return text
conf_reads.read_text = read_then_edit
''')
        self.environment["PYTHONPATH"] = self.environment["PYTHONPATH"] + os.pathsep + str(hook)
        operations = ("agents_set_row direct.impl gpt-b:max",
                      "agents_set_assignment direct claude", "agents_set_all_assignments claude",
                      "agents_set_model gpt-b direct", "agents_set_service_tier fast direct")
        for operation in operations:
            with self.subTest(operation=operation):
                _ = write_registry(self.registry, {"direct.options": {"note": "original"}}, base_text=DEFAULTS)
                result = self.bash('''
eval "$(declare -f models_registry_store | sed '1s/models_registry_store/saved_registry_store/')"
models_registry_store() {
    sed 's/note=intermediate/note=latest/' "$CONF_DIR/models.conf" > "$CONF_DIR/models.conf.peer"
    mv "$CONF_DIR/models.conf.peer" "$CONF_DIR/models.conf"
    saved_registry_store "$@"
}
''' + operation)
                self.assert_ok(result)
                self.assertEqual(self.value("direct.options", "note"), "latest")

    def test_a_stray_local_registry_changes_neither_shell_nor_python_readers(self) -> None:
        stray = self.registry.with_name("agents.local.conf")
        _ = write_registry(stray, {"direct.codex": {"impl": "gpt-b:max"},
                                   "assignments": {"direct": "claude"}})
        stray_contents = stray.read_text()
        result = self.bash('agents_resolve direct.impl && printf "%s:%s:%s" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT"')
        self.assert_ok(result)
        self.assertEqual(result.stdout, "codex:gpt-a:high")
        with mock.patch.dict(os.environ, self.environment):
            self.assertEqual(models_registry.registry_text(), DEFAULTS)
        self.assertEqual(stray.read_text(), stray_contents)

    def test_each_shell_writer_replaces_the_shared_file_without_touching_an_open_reader(self) -> None:
        operations = (
            ("agents_set_row direct.impl gpt-b:max", "direct.codex", "impl", "gpt-b:max"),
            ("agents_set_assignment direct claude", "assignments", "direct", "claude"),
            ("agents_set_all_assignments claude", "assignments", "direct", "claude"),
            ("agents_set_model gpt-b", "direct.codex", "impl", "gpt-b:high"),
            ("agents_set_service_tier fast direct", "direct.options", "codex_service_tier", "fast"),
        )
        for operation, section, key, expected in operations:
            with self.subTest(operation=operation):
                _ = write_registry(self.registry, base_text=DEFAULTS)
                self.registry.chmod(0o640)
                with self.registry.open() as before:
                    original_inode = self.registry.stat().st_ino
                    result = self.bash(operation)
                    self.assert_ok(result)
                    self.assertNotEqual(self.registry.stat().st_ino, original_inode)
                    self.assertEqual(before.read(), DEFAULTS, "writer truncated an existing reader's file")
                self.assertEqual(self.value(section, key), expected)
                self.assertEqual(self.registry.stat().st_mode & 0o777, 0o640)
                self.assertFalse(self.registry.with_name("agents.local.conf").exists())

    def test_the_python_writer_replaces_the_file_atomically_and_ignores_stray_local_rows(self) -> None:
        _ = write_registry(self.registry.with_name("agents.local.conf"), {"direct.codex": {"impl": "gpt-b:low"}})
        self.registry.chmod(0o640)
        with self.registry.open() as before, mock.patch.dict(os.environ, self.environment):
            inode = self.registry.stat().st_ino
            changed = models_registry.store_registry(self.registry, DEFAULTS,
                DEFAULTS.replace("impl=gpt-a:high", "impl=gpt-b:max"), "test row change")
            self.assertTrue(changed)
            self.assertNotEqual(self.registry.stat().st_ino, inode)
            self.assertEqual(before.read(), DEFAULTS)
        self.assertEqual(self.value("direct.codex", "impl"), "gpt-b:max")
        self.assertEqual(self.registry.stat().st_mode & 0o777, 0o640)

    def test_the_registry_writer_persists_the_replacement_directory_entry(self) -> None:
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(atomic_file, "sync_folder", wraps=atomic_file.sync_folder) as sync):
            self.assertTrue(models_registry.store_registry(self.registry, DEFAULTS,
                DEFAULTS.replace("impl=gpt-a:high", "impl=gpt-b:max"), "row edit"))
        sync.assert_called_once_with(self.registry.parent)

    def test_catalog_sync_adds_a_model_and_effort_retains_peer_rows_and_is_idle_when_current(self) -> None:
        prepare_catalog(self.root, self.environment)
        self.registry.chmod(0o640)
        with self.registry.open() as before:
            inode = self.registry.stat().st_ino
            result = self.command("bash", str(AGENTS / "sync_codex_catalog.sh"))
            self.assert_ok(result)
            self.assertNotEqual(self.registry.stat().st_ino, inode)
            self.assertEqual(before.read(), DEFAULTS)
        self.assertEqual(set(self.value("codex.agents", "gpt-a").split(",")), {"low", "high", "max", "xhigh"})
        self.assertEqual(self.value("codex.agents", "gpt-b"), "low,high,max")
        self.assertEqual(self.value("codex.agents", "gpt-new"), "high")
        self.assertEqual(self.registry.stat().st_mode & 0o777, 0o640)
        snapshot = self.registry.stat()
        contents = self.registry.read_bytes()
        self.assert_ok(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")))
        self.assertEqual((self.registry.stat().st_ino, self.registry.stat().st_mtime_ns),
                         (snapshot.st_ino, snapshot.st_mtime_ns))
        self.assertEqual(self.registry.read_bytes(), contents)


@final
class RegistryPublishingTests(RegistryFixture):
    checkout: Path = Path()
    competitor: Path = Path()
    remote: Path = Path()
    initial: ClassVar[str]
    publication_root: ClassVar[Path]
    publication_seed: ClassVar[Path]
    publication_environment: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        builder = cls(methodName="runTest")
        cls.addClassCleanup(builder.doCleanups)
        cls.initial = builder.build_publication_fixture()
        cls.publication_root = builder.root
        cls.publication_environment = dict(builder.environment)
        seed_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="agents-publication-seed-")))
        cls.publication_seed = seed_root / "case"
        _ = shutil.copytree(builder.root, cls.publication_seed, symlinks=True)
        shutil.rmtree(builder.root)

    @override
    def setUp(self) -> None:
        self.root = self.publication_root
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.publication_seed, self.root, symlinks=True)
        self.home = self.root / "home"
        self.registry = self.home / ".claude/config/models.conf"
        self.checkout = self.home / ".claude"
        self.command_directory = self.checkout
        self.competitor = self.root / "competitor"
        self.remote = self.root / "origin.git"
        self.environment = dict(self.publication_environment)
        refreshed = self.command(GIT, "update-index", "--refresh")
        self.assertEqual(refreshed.returncode, 1, refreshed.stdout + refreshed.stderr)
        _ = self.git("update-index", "--refresh", cwd=self.competitor)

    def build_publication_fixture(self) -> str:
        self.set_up_registry("home/.claude/config/models.conf", publishing=True)
        self.checkout = self.home / ".claude"
        self.command_directory = self.checkout
        self.competitor = self.root / "competitor"
        self.remote = self.root / "origin.git"
        _ = (self.checkout / "dirty.txt").write_text("committed dirty base\n")
        _ = (self.checkout / "staged.txt").write_text("committed staged base\n")
        _ = self.git("init", "--bare", "--initial-branch=main", str(self.remote), cwd=self.root)
        _ = self.git("init", "--initial-branch=main")
        _ = self.git("add", "config/models.conf", "dirty.txt", "staged.txt")
        _ = self.git("commit", "-m", "fixture")
        _ = self.git("remote", "add", "origin", str(self.remote))
        _ = self.git("push", "--set-upstream", "origin", "main")
        _ = self.git("clone", str(self.remote), str(self.competitor), cwd=self.root)
        initial = self.git("rev-parse", "HEAD").strip()
        _ = (self.checkout / "dirty.txt").write_text("uncommitted dirty edit\n")
        _ = (self.checkout / "staged.txt").write_text("staged user edit\n")
        _ = self.git("add", "staged.txt")
        _ = (self.checkout / "staged.txt").write_text("staged user edit plus unstaged edit\n")
        return initial

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        result = self.command(GIT, *arguments, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def edit(self, operation: str = "agents_set_row direct.impl gpt-b:max") -> subprocess.CompletedProcess[str]:
        return self.bash(operation)

    def dirty_state(self) -> tuple[str, str, str]:
        return (self.git("diff", "--", "dirty.txt", "staged.txt"),
                self.git("diff", "--cached", "--", "dirty.txt", "staged.txt"),
                self.git("ls-files", "--stage", "dirty.txt", "staged.txt"))

    def assert_live_only(self, before: bytes) -> None:
        """A refused publication keeps the edited row live and changes no other row."""
        edits = registry_rows.changes(before.decode(), self.registry.read_text())
        self.assertEqual([(edit.key, edit.replacement) for edit in edits], [("impl", "impl=gpt-b:max")])

    def assert_published(self, before: tuple[str, str, str], expected: str = "impl=gpt-b:max") -> None:
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.git("rev-parse", "origin/main").strip())
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(),
                         self.git("rev-parse", "HEAD").strip())
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines(),
                         ["config/models.conf"])
        self.assertTrue(self.git("log", "-1", "--format=%s").startswith("config(models): "))
        self.assertIn(expected, self.registry.read_text())
        self.assertEqual(self.dirty_state(), before)
        self.assertFalse(self.registry.with_name("agents.local.conf").exists())

    def assert_writer_publishes(self, operation: str, expected: str) -> None:
        before = self.dirty_state()
        result = self.edit(operation)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before, expected)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_a_row_writer_publishes_only_the_registry_and_preserves_dirty_and_staged_files(self) -> None:
        self.assert_writer_publishes("agents_set_row direct.impl gpt-b:max", "impl=gpt-b:max")

    def test_publication_uses_models_prefixes_for_its_private_git_indexes(self) -> None:
        binaries = self.root / "git-probe"
        binaries.mkdir()
        captured = self.root / "index-paths"
        wrapper = binaries / "git"
        _ = wrapper.write_text('#!/bin/bash\n'
                               + 'if [[ -n "${GIT_INDEX_FILE:-}" ]]; then\n'
                               + '  printf "%s\\n" "$GIT_INDEX_FILE" >> "$TEST_INDEX_PATHS"\n'
                               + 'fi\nexec "$TEST_REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        self.environment.update(PATH=str(binaries) + os.pathsep + self.environment["PATH"],
                                TEST_INDEX_PATHS=str(captured), TEST_REAL_GIT=GIT)
        self.assert_writer_publishes("agents_set_row direct.impl gpt-b:max", "impl=gpt-b:max")
        paths = captured.read_text().splitlines()
        self.assertTrue(paths)
        self.assertTrue(all(Path(path).parent.name.startswith("models-") for path in paths), paths)

    def test_an_assignment_writer_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_assignment direct claude", "direct=claude")

    def test_the_all_assignments_writer_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_all_assignments claude", "direct=claude")

    def test_a_model_sweep_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_model gpt-b direct", "impl=gpt-b:high")

    def test_a_service_tier_writer_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_service_tier fast direct", "codex_service_tier=fast")

    def test_the_agent_admin_command_publishes_its_row_edit(self) -> None:
        before = self.dirty_state()
        result = self.command("bash", str(AGENTS / "default_models.sh"), "direct.impl", "gpt-b:max")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_the_python_writer_publishes_only_the_registry(self) -> None:
        before = self.dirty_state()
        program = ("from pathlib import Path; from scripts.lib import models_registry; "
                   + "p=models_registry.registry_path(); before=p.read_text(); "
                   + "models_registry.store_registry(p,before,before.replace('impl=gpt-a:high','impl=gpt-b:max'),'row edit')")
        result = self.command(sys.executable, "-c", program)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

        with self.subTest(holder="another process"):
            program = ("from scripts.lib import models_registry; "
                       "p=models_registry.registry_path(); before=p.read_text(); "
                       "models_registry.store_registry(p,before,before.replace('review=gpt-a:high','review=gpt-b:max'),'row edit')")
            _ = publish_after_contender(self, self.checkout, self.remote, [sys.executable, "-c", program],
                                    self.environment, cwd=self.checkout)
            self.assert_published(before, expected="review=gpt-b:max")

    def test_identical_edit_publishes_after_interruption_following_the_atomic_write(self) -> None:
        before = self.dirty_state()
        program = '''
from scripts.lib import models_registry
name = 'write_text_atomic' if hasattr(models_registry, 'write_text_atomic') else '_atomic_write'
write = getattr(models_registry, name)
def interrupted(path, text):
    write(path, text)
    raise SystemExit(17)
setattr(models_registry, name, interrupted)
p = models_registry.registry_path()
text = p.read_text()
models_registry.store_registry(p, text, text.replace('impl=gpt-a:high', 'impl=gpt-b:max'), 'row edit')
'''
        result = self.command(sys.executable, "-c", program)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertIn("impl=gpt-b:max", self.registry.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assert_ok(self.edit())
        self.assert_published(before)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_push_retry_preserves_an_earlier_unpublished_registry_row(self) -> None:
        _ = self.registry.write_text(self.registry.read_text().replace("review=gpt-a:high", "review=gpt-b:max"))
        _ = self.install_push_race(always_refuse=False)
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before)
        self.assertEqual(self.value("direct.codex", "review"), "gpt-b:max")
        self.assertIn("review=gpt-b:max", self.git("show", "HEAD:config/models.conf"))

    def test_a_lost_push_acknowledgement_reconciles_without_another_commit(self) -> None:
        count = self.install_push_race(always_refuse=False)
        self.environment["TEST_LOSE_ACK"] = "1"
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before)
        self.assertEqual(count.read_text(), "1")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_identical_edit_recovers_after_all_push_attempts_were_rejected(self) -> None:
        _ = self.install_push_race(always_refuse=True)
        self.assertNotEqual(self.edit().returncode, 0)
        self.environment["PATH"] = os.path.dirname(GIT) + os.pathsep + os.environ["PATH"]
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before)

    def publish_pending(self, *, started: bool = False) -> str:
        program = ("from scripts.lib import models_registry; "
                   + "print(models_registry.publish_pending(models_registry.registry_path()))")
        result = (self.command(sys.executable, "-c", program) if started
                  else self.in_process(print_publish_pending))
        self.assert_ok(result)
        return result.stdout.strip()

    def test_a_later_edit_is_live_while_main_is_locked_and_publishes_when_main_is_free(self) -> None:
        before = self.dirty_state()
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        with (common / "main-push.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.environment["MODELS_CONFIG_PUBLISH"] = "later"
            self.assert_ok(self.edit("agents_set_assignment direct claude"))
            self.environment["MODELS_CONFIG_PUBLISH"] = "1"
            self.assertEqual(self.value("assignments", "direct"), "claude")
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
            self.assertEqual(self.publish_pending(), "False")
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.publish_pending(started=True), "True")
        self.assert_published(before, expected="direct=claude")
        self.assertEqual(self.publish_pending(), "False")

    def test_an_edit_during_a_merge_is_live_and_waits_for_the_merge_push(self) -> None:
        before = self.dirty_state()
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        with (common / f"{main_push_lock.MERGE_LOCK_PREFIX}fixture.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assert_ok(self.edit("agents_set_assignment direct claude"))
            self.assertEqual(self.value("assignments", "direct"), "claude")
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
            program = ("from scripts.lib import models_registry; print(models_registry.publish_pending("
                       + "models_registry.registry_path(), leave_to_merge=True))")
            left = self.command(sys.executable, "-c", program)
            self.assert_ok(left)
            self.assertEqual(left.stdout.strip(), "False")
            self.assertEqual(self.publish_pending(), "True")
        self.assert_published(before, expected="direct=claude")

    def test_pending_rows_publish_onto_another_writers_registry_commit(self) -> None:
        self.environment["MODELS_CONFIG_PUBLISH"] = "later"
        self.assert_ok(self.edit("agents_set_assignment direct claude"))
        self.environment["MODELS_CONFIG_PUBLISH"] = "1"
        path = self.competitor / "config/models.conf"
        _ = path.write_text(path.read_text().replace("review=gpt-a:high", "review=gpt-b:max"))
        _ = self.git("commit", "-am", "peer review row", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)
        before = self.dirty_state()
        self.assertEqual(self.publish_pending(), "True")
        self.assert_published(before, expected="direct=claude")
        self.assertIn("review=gpt-b:max", self.git("show", "HEAD:config/models.conf"))

    def assert_obstructed_fast_forward_is_refused(self, obstruction: str, *, accepted_push: bool,
                                                directory_obstruction: bool = False) -> None:
        if accepted_push:
            program = '''
from scripts.lib import land_main, models_registry
land = land_main.land
def interrupted(*arguments, **keywords):
    _ = land(*arguments, **keywords)
    raise SystemExit(17)
land_main.land = interrupted
p = models_registry.registry_path()
text = p.read_text()
models_registry.store_registry(p, text, text.replace('impl=gpt-a:high', 'impl=gpt-b:max'), 'row edit')
'''
            interrupted = self.command(sys.executable, "-c", program)
            self.assertEqual(interrupted.returncode, 17, interrupted.stdout + interrupted.stderr)
            self.assertIn("impl=gpt-b:max", self.git("--git-dir", str(self.remote), "show", "main:config/models.conf"))
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
            _ = self.git("pull", "--ff-only", "origin", "main", cwd=self.competitor)

        remote_registry = self.competitor / "config/models.conf"
        _ = remote_registry.write_text(remote_registry.read_text().replace("review=gpt-a:high", "review=gpt-b:low"))
        local_obstruction = self.checkout / obstruction
        if obstruction != "dirty.txt":
            if directory_obstruction:
                local_obstruction = local_obstruction / "local-work.txt"
            local_obstruction.parent.mkdir(parents=True, exist_ok=True)
            _ = local_obstruction.write_text("untracked local work\n")
        remote_obstruction = self.competitor / obstruction
        remote_obstruction.parent.mkdir(parents=True, exist_ok=True)
        _ = remote_obstruction.write_text("peer work\n")
        _ = self.git("add", "config/models.conf", obstruction, cwd=self.competitor)
        _ = self.git("commit", "-m", "peer registry and file changes", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)

        head = self.git("rev-parse", "HEAD")
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        registry_bytes, index_bytes = self.registry.read_bytes(), index.read_bytes()
        obstruction_bytes = local_obstruction.read_bytes()
        refused = self.edit()
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("the rows are live; main does not have them yet: registry publication refused",
                      refused.stdout + refused.stderr)
        if accepted_push:
            # The interrupted edit already wrote the row live.
            self.assertEqual(self.registry.read_bytes(), registry_bytes)
        else:
            self.assert_live_only(registry_bytes)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(local_obstruction.read_bytes(), obstruction_bytes)

    def test_recovery_refuses_a_dirty_conflicting_file_without_changing_the_registry_index_or_head(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("dirty.txt", accepted_push=True)

    def test_recovery_refuses_an_untracked_obstruction_without_changing_the_registry_index_or_head(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked.txt", accepted_push=True)

    def test_recovery_refuses_an_untracked_directory_in_the_way_of_a_remote_file(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked-directory", accepted_push=True,
                                                     directory_obstruction=True)

    def test_an_ordinary_fast_forward_refuses_a_dirty_conflicting_file_without_changing_the_index(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("dirty.txt", accepted_push=False)

    def test_an_ordinary_fast_forward_refuses_an_untracked_obstruction_without_changing_the_index(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked.txt", accepted_push=False)

    def test_an_ordinary_fast_forward_refuses_an_untracked_directory_in_the_way_of_a_remote_file(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked-directory", accepted_push=False,
                                                     directory_obstruction=True)

    def test_a_lost_acknowledgement_does_not_reapply_an_already_shared_edit(self) -> None:
        count = self.install_push_race(always_refuse=False)
        self.environment.update(TEST_LOSE_ACK="1", TEST_ADVANCE_ACCEPTED="1")
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before, "impl=gpt-a:low")
        self.assertEqual(count.read_text(), "1")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "2")

    def test_current_catalog_sync_recovers_its_previous_unshared_additions(self) -> None:
        prepare_catalog(self.root, self.environment)
        _ = self.install_push_race(always_refuse=True)
        self.assertNotEqual(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")).returncode, 0)
        self.environment["PATH"] = str(self.root / "catalog-bin") + os.pathsep + os.environ["PATH"]
        before = self.dirty_state()
        self.assert_ok(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")))
        self.assert_published(before, "gpt-new=high")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_the_showrunner_effort_writer_publishes_the_director_launch_row(self) -> None:
        before = self.dirty_state()
        program = ("from scripts.production import unit_effort; import os, sys; "
                   + "from scripts.lib import models_registry; "
                   + "problem=unit_effort.set_row('opus','max',models_registry.edit_base(os.environ)); "
                   + "print(problem); sys.exit(bool(problem))")
        result = self.command(str(REPO / "scripts/lib/py"), "-c", program)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before, "director=opus:max")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_catalog_sync_publishes_additions_once_and_does_not_write_or_publish_without_new_rows(self) -> None:
        prepare_catalog(self.root, self.environment)
        before = self.dirty_state()
        result = self.command("bash", str(AGENTS / "sync_codex_catalog.sh"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before, "gpt-new=high")
        self.assertIn("gpt-b=low,high,max", self.registry.read_text())
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")
        head, contents, snapshot = self.git("rev-parse", "HEAD"), self.registry.read_bytes(), self.registry.stat()
        second = self.command("bash", str(AGENTS / "sync_codex_catalog.sh"))
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "origin/main"), head)
        self.assertEqual(self.registry.read_bytes(), contents)
        self.assertEqual((self.registry.stat().st_ino, self.registry.stat().st_mtime_ns),
                         (snapshot.st_ino, snapshot.st_mtime_ns))
        self.assertEqual(self.dirty_state(), before)

    @unittest.skipUnless(sys.platform == "linux", "the Mac publishes its catalog rows in place")
    def test_catalog_rows_are_live_at_once_on_natedev_and_the_notes_pass_publishes_them(self) -> None:
        prepare_catalog(self.root, self.environment)
        _ = self.environment.pop("MODELS_CONFIG_PUBLISH")
        before = self.dirty_state()
        self.assert_ok(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")))
        self.assertIn("gpt-new=high", self.registry.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.environment["MODELS_CONFIG_PUBLISH"] = "1"
        self.assertEqual(self.publish_pending(), "True")
        self.assert_published(before, "gpt-new=high")

    def test_a_behind_checkout_fast_forwards_before_applying_the_row_edit(self) -> None:
        path = self.competitor / "config/models.conf"
        _ = path.write_text(path.read_text().replace("review=gpt-a:high", "review=gpt-b:low"))
        _ = self.git("add", "config/models.conf", cwd=self.competitor)
        _ = self.git("commit", "-m", "peer review row", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before)
        self.assertIn("review=gpt-b:low", self.registry.read_text())

    def commit_local_work(self) -> str:
        local_file = self.checkout / "local-commit.txt"
        _ = local_file.write_text("local history\n")
        _ = self.git("add", "local-commit.txt")
        _ = self.git("commit", "--only", "-m", "local work", "--", "local-commit.txt")
        return self.git("rev-parse", "HEAD").strip()

    def test_an_ahead_checkout_keeps_the_row_live_and_never_pushes_its_local_commits(self) -> None:
        local_head = self.commit_local_work()
        registry = self.registry.read_bytes()
        unrelated_files = {name: (self.checkout / name).read_bytes()
                           for name in ("dirty.txt", "staged.txt", "local-commit.txt")}

        result = self.edit()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("commits that are not on origin/main", result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), local_head)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.assert_live_only(registry)
        for name, contents in unrelated_files.items():
            self.assertEqual((self.checkout / name).read_bytes(), contents)

    def test_an_already_contained_target_leaves_the_registry_index_and_head_unchanged(self) -> None:
        _ = self.registry.write_text(self.registry.read_text().replace("impl=gpt-a:high", "impl=gpt-b:max"))
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        registry_bytes, index_bytes = self.registry.read_bytes(), index.read_bytes()
        program = ("import sys; from pathlib import Path; from scripts.lib import models_registry; "
                   + "models_registry._fast_forward(Path.cwd(), models_registry.registry_path(), "
                   + "sys.argv[1], registry_already_shared=True)")
        self.assert_ok(self.command(sys.executable, "-c", program, self.initial))
        self.assertEqual(self.registry.read_bytes(), registry_bytes)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)

    def test_another_fetch_between_the_fetch_and_the_read_does_not_change_the_target(self) -> None:
        _ = self.git("checkout", "-b", "phases", cwd=self.competitor)
        _ = (self.competitor / "phases.txt").write_text("another branch\n")
        _ = self.git("add", "phases.txt", cwd=self.competitor)
        _ = self.git("commit", "-m", "another branch", cwd=self.competitor)
        _ = self.git("push", "origin", "phases", cwd=self.competitor)
        program = "\n".join((
            "from pathlib import Path",
            "from scripts.lib import models_registry",
            "real = models_registry._git",
            "def peer(repo, *arguments, **options):",
            "    output = real(repo, *arguments, **options)",
            "    if arguments[:1] == ('fetch',):",
            "        _ = real(repo, 'fetch', 'origin', 'phases')",
            "    return output",
            "models_registry._git = peer",
            "print(models_registry._fetch(Path.cwd(), 'main'))",
        ))
        result = self.command(sys.executable, "-c", program)
        self.assert_ok(result)
        self.assertEqual(result.stdout.strip(), self.initial)

    def assert_unfinished_merge_is_refused(self, *, ahead: bool, unmerged: bool,
                                          merge_head_present: bool = True) -> None:
        if ahead:
            _ = self.commit_local_work()
        merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
        if merge_head_present:
            _ = merge_head.write_text(self.initial + "\n")
        blob = self.git("rev-parse", "HEAD:dirty.txt").strip()
        merge_file = self.checkout / "merge-work.txt"
        _ = merge_file.write_text("resolved local work\n")
        if unmerged:
            result = self.command(GIT, "update-index", "--index-info",
                                  input_text="".join(f"100644 {blob} {stage}\tmerge-work.txt\n" for stage in (1, 2, 3)))
            self.assert_ok(result)
        else:
            _ = self.git("add", "merge-work.txt")
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        registry_bytes, index_bytes = self.registry.read_bytes(), index.read_bytes()
        head, remote = self.git("rev-parse", "HEAD"), self.git("--git-dir", str(self.remote), "rev-parse", "main")
        merge_bytes = merge_head.read_bytes() if merge_head_present else b""
        unmerged_entries = self.git("ls-files", "--unmerged")

        refused = self.edit()

        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("the rows are live; main does not have them yet: registry publication refused",
                      refused.stdout + refused.stderr)
        self.assert_live_only(registry_bytes)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main"), remote)
        self.assertEqual(merge_head.exists(), merge_head_present)
        if merge_head_present:
            self.assertEqual(merge_head.read_bytes(), merge_bytes)
        self.assertEqual(self.git("ls-files", "--unmerged"), unmerged_entries)
        self.assertEqual(merge_file.read_text(), "resolved local work\n")

    def test_an_equal_remote_refuses_a_fully_staged_unfinished_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=False, unmerged=False)

    def test_an_equal_remote_refuses_an_unresolved_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=False, unmerged=True)

    def test_an_ahead_checkout_refuses_a_fully_staged_unfinished_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=True, unmerged=False)

    def test_an_ahead_checkout_refuses_an_unresolved_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=True, unmerged=True)

    def test_unmerged_index_entries_refuse_publication_even_without_merge_head(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=False, unmerged=True, merge_head_present=False)

    def test_divergence_refuses_publication_and_keeps_only_the_row_live(self) -> None:
        _ = (self.checkout / "local-commit.txt").write_text("local history\n")
        _ = self.git("add", "local-commit.txt")
        _ = self.git("commit", "--only", "-m", "local divergence", "--", "local-commit.txt")
        _ = (self.competitor / "peer.txt").write_text("remote history\n")
        _ = self.git("add", "peer.txt", cwd=self.competitor)
        _ = self.git("commit", "-m", "remote divergence", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)
        before, contents = self.dirty_state(), self.registry.read_bytes()
        head = self.git("rev-parse", "HEAD")
        result = self.edit()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout + result.stderr, "(?i)fast.forward|diverg")
        self.assert_live_only(contents)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.dirty_state(), before)

    def install_push_race(self, *, always_refuse: bool, obstruction: str = "",
                          unfinished_merge: bool = False,
                          accepted_merge: Literal["none", "merge_head", "unmerged_index"] = "none") -> Path:
        binaries = self.root / "bin"
        binaries.mkdir()
        count = self.root / "push-count"
        wrapper = binaries / "git-push-race.py"
        _ = wrapper.write_text('''#!/usr/bin/env python3
import os
import pathlib
import shutil
import subprocess
import sys
arguments = sys.argv[1:]
real = os.environ["TEST_REAL_GIT"]
def start_merge(git_dir, unmerged=False):
    if unmerged:
        blob = subprocess.check_output([real, "rev-parse", "HEAD:dirty.txt"], text=True).strip()
        entries = "".join(f"100644 {blob} {stage}\\tmerge-work.txt\\n" for stage in (1, 2, 3))
        subprocess.run([real, "update-index", "--index-info"], input=entries, text=True, check=True)
    else:
        head = subprocess.check_output([real, "rev-parse", "HEAD"], text=True)
        (git_dir / "MERGE_HEAD").write_text(head)
def snapshot_state(name, git_dir, counter):
    snapshot = counter.parent / name
    snapshot.mkdir()
    shutil.copyfile("config/models.conf", snapshot / "models.conf")
    shutil.copyfile(git_dir / "index", snapshot / "index")
    (snapshot / "HEAD").write_bytes(subprocess.check_output([real, "rev-parse", "HEAD"]))
def advance_peer(accepted=False):
    peer = pathlib.Path(os.environ["TEST_COMPETITOR"])
    if accepted:
        subprocess.run([real, "pull", "--ff-only", "origin", "main"], cwd=peer, check=True, capture_output=True)
    registry = peer / "config/models.conf"
    text = registry.read_text()
    if accepted:
        text = text.replace("impl=gpt-b:max", "impl=gpt-a:low")
    else:
        text = text.replace("impl=gpt-a:high", "impl=gpt-a:low").replace("review=gpt-a:high", "review=gpt-b:low")
    registry.write_text(text)
    paths = ["config/models.conf"]
    obstruction = os.environ["TEST_OBSTRUCTION"]
    if obstruction:
        (peer / obstruction).write_text("peer work\\n")
        paths.append(obstruction)
    subject = "config(models): later peer edit" if accepted else "concurrent row edits"
    for command in (["add", *paths], ["commit", "-m", subject], ["push", "origin", "main"]):
        subprocess.run([real, *command], cwd=peer, check=True, capture_output=True)
if "push" in arguments:
    counter = pathlib.Path(os.environ["TEST_PUSH_COUNT"])
    attempt = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(attempt))
    if attempt == 1:
        git_dir = pathlib.Path(subprocess.check_output([real, "rev-parse", "--absolute-git-dir"], text=True).strip())
        accepted_merge = os.environ["TEST_ACCEPTED_MERGE"]
        if accepted_merge != "none":
            subprocess.run([real, *arguments], check=True)
            start_merge(git_dir, unmerged=accepted_merge == "unmerged_index")
            snapshot_state("after-push", git_dir, counter)
            sys.exit(0)
        if os.environ["TEST_UNFINISHED_MERGE"] == "1":
            start_merge(git_dir)
        snapshot_state("before-retry", git_dir, counter)
    if os.environ.get("TEST_LOSE_ACK") == "1":
        result = subprocess.run([real, *arguments], check=False)
        if result.returncode == 0 and os.environ.get("TEST_ADVANCE_ACCEPTED") == "1":
            advance_peer(accepted=True)
        sys.exit(result.returncode or 1)
    if os.environ["TEST_REJECT_ALL"] == "1":
        print("! [rejected] main -> main (test remote refused push)", file=sys.stderr)
        sys.exit(1)
    if attempt == 1:
        advance_peer()
os.execv(real, [real, *arguments])
''')
        wrapper.chmod(0o755)
        # Only a push needs the race, so the other git calls start no Python process.
        stand_in = binaries / "git"
        _ = stand_in.write_text('#!/bin/bash\nfor argument in "$@"; do\n'
                                + f'  [[ "$argument" == push ]] && exec python3 {shlex.quote(str(wrapper))} "$@"\n'
                                + 'done\nexec "$TEST_REAL_GIT" "$@"\n')
        stand_in.chmod(0o755)
        self.environment.update(PATH=str(binaries) + os.pathsep + self.environment["PATH"],
                                TEST_REAL_GIT=GIT, TEST_PUSH_COUNT=str(count),
                                TEST_COMPETITOR=str(self.competitor), TEST_REJECT_ALL="1" if always_refuse else "0",
                                TEST_OBSTRUCTION=obstruction, TEST_UNFINISHED_MERGE="1" if unfinished_merge else "0",
                                TEST_ACCEPTED_MERGE=accepted_merge)
        return count

    def assert_accepted_push_preserves_local_merge(self, *, unmerged: bool) -> None:
        count = self.install_push_race(always_refuse=False,
                                       accepted_merge="unmerged_index" if unmerged else "merge_head")

        refused = self.edit()

        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn(f"{self.registry} is shared, but local reconciliation failed", refused.stderr)
        self.assertNotIn("registry publication refused", refused.stderr)
        self.assertEqual(count.read_text(), "1")
        snapshot = self.root / "after-push"
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        self.assertEqual(self.registry.read_bytes(), (snapshot / "models.conf").read_bytes())
        self.assertEqual(index.read_bytes(), (snapshot / "index").read_bytes())
        head = (snapshot / "HEAD").read_text()
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        remote = self.git("--git-dir", str(self.remote), "rev-parse", "main").strip()
        self.assertNotEqual(remote, head.strip())
        self.assertEqual(self.git("rev-parse", f"{remote}^"), head)
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", remote).splitlines(),
                         ["config/models.conf"])
        self.assertEqual(self.git("show", f"{remote}:config/models.conf").encode(),
                         (snapshot / "models.conf").read_bytes())
        self.assertIn("impl=gpt-b:max", self.git("show", f"{remote}:config/models.conf"))
        merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
        self.assertEqual(merge_head.exists(), not unmerged)
        if unmerged:
            self.assertIn("merge-work.txt", self.git("ls-files", "--unmerged"))
        else:
            self.assertEqual(merge_head.read_text(), head)

    def test_a_successful_push_preserves_a_merge_started_before_local_reconciliation(self) -> None:
        self.assert_accepted_push_preserves_local_merge(unmerged=False)

    def test_a_successful_push_preserves_unmerged_entries_without_merge_head_before_local_reconciliation(self) -> None:
        self.assert_accepted_push_preserves_local_merge(unmerged=True)

    def assert_retry_refuses_before_rewriting(self, *, obstruction: str = "", unfinished_merge: bool = False,
                                            accepted: bool = False) -> None:
        if obstruction == "untracked.txt":
            _ = (self.checkout / obstruction).write_text("untracked local work\n")
        count = self.install_push_race(always_refuse=False, obstruction=obstruction,
                                       unfinished_merge=unfinished_merge)
        if accepted:
            self.environment.update(TEST_LOSE_ACK="1", TEST_ADVANCE_ACCEPTED="1")
        obstruction_bytes = (self.checkout / obstruction).read_bytes() if obstruction else b""
        head = self.git("rev-parse", "HEAD")

        refused = self.edit()

        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertEqual(count.read_text(), "1", refused.stdout + refused.stderr)
        expected = "is shared, but local reconciliation failed" if accepted else "is edited but not shared"
        self.assertIn(expected, refused.stdout + refused.stderr)
        self.assertNotIn("registry publication refused", refused.stdout + refused.stderr)
        snapshot = self.root / "before-retry"
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        self.assertEqual(self.registry.read_bytes(), (snapshot / "models.conf").read_bytes())
        self.assertEqual(index.read_bytes(), (snapshot / "index").read_bytes())
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main"),
                         self.git("rev-parse", "HEAD", cwd=self.competitor))
        if obstruction:
            self.assertEqual((self.checkout / obstruction).read_bytes(), obstruction_bytes)
        if unfinished_merge:
            merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
            self.assertEqual(merge_head.read_text(), head)

    def test_a_rejected_push_refuses_a_new_unfinished_merge_before_another_write_or_push(self) -> None:
        self.assert_retry_refuses_before_rewriting(unfinished_merge=True)

    def test_a_rejected_push_refuses_a_dirty_peer_path_before_another_write_or_push(self) -> None:
        self.assert_retry_refuses_before_rewriting(obstruction="dirty.txt")

    def test_a_rejected_push_refuses_an_untracked_peer_path_before_another_write_or_push(self) -> None:
        self.assert_retry_refuses_before_rewriting(obstruction="untracked.txt")

    def test_an_accepted_push_reports_a_local_reconciliation_obstruction_as_shared(self) -> None:
        self.assert_retry_refuses_before_rewriting(obstruction="dirty.txt", accepted=True)

    def test_a_rejected_push_reapplies_the_same_row_on_the_new_remote_tip(self) -> None:
        count = self.install_push_race(always_refuse=False)
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(count.read_text(), "2")
        self.assert_published(before)
        self.assertIn("review=gpt-b:low", self.registry.read_text())
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "2")

    def test_three_rejected_pushes_say_the_file_is_edited_but_not_shared(self) -> None:
        count = self.install_push_race(always_refuse=True)
        before = self.dirty_state()
        result = self.edit()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(count.read_text(), "3")
        self.assertRegex(result.stdout + result.stderr, "(?i)edited.*not shared")
        self.assertIn("impl=gpt-b:max", self.registry.read_text())
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.assertEqual(self.dirty_state(), before)

    def test_disabled_publishing_edits_without_committing_or_pushing(self) -> None:
        self.environment["MODELS_CONFIG_PUBLISH"] = "0"
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("impl=gpt-b:max", self.registry.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.assertEqual(self.dirty_state(), before)

    def test_a_registry_outside_the_real_checkout_is_not_published(self) -> None:
        external = self.root / "external/models.conf"
        external.parent.mkdir()
        _ = write_registry(external, base_text=DEFAULTS)
        self.environment["CONF_DIR"] = str(external.parent)
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("impl=gpt-b:max", external.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.dirty_state(), before)


if __name__ == "__main__":
    _ = unittest.main()

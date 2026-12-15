"""One isolated, complete agent registry for Python and shell tests."""
from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
import fcntl
import io
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from threading import Event, get_ident
import unittest
from contextlib import contextmanager, redirect_stderr
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO, cast, final, override
from unittest.mock import patch
from uuid import uuid4

from scripts.lib import land_main, live_settings, main_push_lock, models_registry, names, registry_rows, waiting_rows
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.checkout_test_support import write_python_tool
from scripts.lib.conf_fixture import APPROVED_CLI_CHOICES
from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.notify import review
from scripts.production import staff
from scripts.production.cli_fixture import invoke_cli

FIXTURE = Path(__file__).with_name("test_models_registry.conf")


@final
@dataclass(frozen=True)
class ExactRows:
    """A section contains only these rows, without inheriting the baseline's rows."""

    rows: Mapping[str, str | None]


RegistryOverrides = Mapping[str, Mapping[str, str | None] | ExactRows]
NO_OVERRIDES: RegistryOverrides = {}


@final
class RegistryReadProbe:
    """Count registry opens in every Python child of a fixture launch."""

    def __init__(self, root: Path, registry: Path) -> None:
        self.directory = root / "registry-read-probe"
        self.directory.mkdir(exist_ok=True)
        self.log = self.directory / "reads"
        self.registry = registry.resolve()
        self.local_reads = 0
        _ = (self.directory / "sitecustomize.py").write_text('''import os, sys
target = os.environ.get("TEST_REGISTRY_PATH", "")
log = os.environ.get("TEST_REGISTRY_READS", "")
def registry_open(event, arguments):
    if event != "open" or not target or not log:
        return
    path, mode, flags = arguments
    if not isinstance(path, (str, bytes)) or os.fsdecode(path) != target:
        return
    if (isinstance(mode, str) and "r" in mode) or (mode is None and flags & os.O_ACCMODE == os.O_RDONLY):
        descriptor = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, (str(os.getpid()) + " " + sys.argv[0] + "\\n").encode())
        finally:
            os.close(descriptor)
sys.addaudithook(registry_open)
''')
        self.clear()

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        return {**environment, "TEST_REGISTRY_PATH": str(self.registry), "TEST_REGISTRY_READS": str(self.log),
                "PYTHONPATH": str(self.directory) + os.pathsep + environment.get("PYTHONPATH", "")}

    @contextmanager
    def active(self, environment: Mapping[str, str]) -> Generator[None]:
        from scripts.lib import models_registry

        self.local_reads = 0
        with patch.dict(os.environ, self.environment(environment)), \
                patch.object(models_registry, "registry_text", wraps=models_registry.registry_text) as reads:
            try:
                yield
            finally:
                self.local_reads = reads.call_count

    def total(self) -> int:
        return self.local_reads + len(self.reads())

    def reads(self) -> list[str]:
        return self.log.read_text().splitlines()

    def clear(self) -> None:
        self.local_reads = 0
        _ = self.log.write_text("")


def registry_text(overrides: RegistryOverrides = NO_OVERRIDES, *,
                  replace_sections: Sequence[str] = (), base_text: str = "",
                  bare_rows: Sequence[str] = ()) -> str:
    """Merge row overrides; ExactRows replaces one section, including assignments."""
    sections: dict[str, dict[str, str | None]] = {}
    section = ""
    for line in (base_text or FIXTURE.read_text(encoding="utf-8")).splitlines():
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            _ = sections.setdefault(section, {})
        elif "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            sections.setdefault(section, {})[key.strip()] = value
        elif line.strip() and not line.lstrip().startswith("#"):
            sections.setdefault(section, {})[line.strip()] = None
    replaced = set(replace_sections)
    if not base_text:
        _ = sections.setdefault("production.claude", {}).setdefault("showrunner", "opus:high")
    replaced.update(section for section, rows in overrides.items() if isinstance(rows, ExactRows))
    for section in replaced:
        sections[section] = {}
    for section, rows in overrides.items():
        target = sections.setdefault(section, {})
        for key, value in (rows.rows if isinstance(rows, ExactRows) else rows).items():
            if value is None:
                _ = target.pop(key, None)
            else:
                target[key] = value
    for address in bare_rows:
        section, key = address.rsplit("/", 1)
        sections.setdefault(section, {})[key] = None
    return "\n\n".join(f"[{section}]\n" + "\n".join(key if value is None else f"{key}={value}"
                                                   for key, value in rows.items())
                          for section, rows in sections.items() if rows) + "\n"


def write_registry(path: Path, overrides: RegistryOverrides = NO_OVERRIDES, *,
                   replace_sections: Sequence[str] = (), update: bool = False, base_text: str = "",
                   bare_rows: Sequence[str] = ()) -> Path:
    """Write a fixture registry, refusing the user's real models.conf."""
    real_config = (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude/config").resolve()
    if path.resolve() == real_config / "models.conf":
        raise AssertionError(f"test registry must be temporary: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    base_text = path.read_text(encoding="utf-8") if update and path.exists() else base_text
    _ = path.write_text(registry_text(overrides, replace_sections=replace_sections, base_text=base_text,
                                    bare_rows=bare_rows), encoding="utf-8")
    return path


def claude_catalog_environment(directory: Path, targets: Mapping[str, str]) -> dict[str, str]:
    """Create a catalog and CLI fixture for a Claude account."""
    catalog = directory / "cache/model-catalog/fixture-cc.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    _ = catalog.write_text(json.dumps({
        "fetchedAt": 2000,
        "catalog": {"config": {
            "provider_alias_targets": {word: {"default": target} for word, target in targets.items()},
            "models": [{"id": target, "min_claude_code_version": "2.1.319"} for target in targets.values()],
        }},
    }))
    binaries = directory / "bin"
    binaries.mkdir(exist_ok=True)
    claude = binaries / "claude"
    _ = claude.write_text("#!/bin/sh\nprintf '%s\\n' '2.1.319 (Claude Code)'\n")
    claude.chmod(0o755)
    return {"CLAUDE_CONFIG_DIR": str(directory), "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", "")}


class RegistryPublicationTests(ScriptRepositoryTestCase):
    def claude_account_fixture(self, label: str) -> Path:
        directory = self.home / f".{label}"
        login = f"{label}@example.invalid"
        _ = self.write(directory / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
        _ = self.write(self.root / "notes" / f"{label}.md", f"---\nlogin: {login}\n---\n")
        self.environment["AGENT_NOTES_DIR"] = str(self.root / "notes")
        return directory

    def migration_claude_environment(self, *models: str) -> dict[str, str]:
        account_home = self.claude_account_fixture("claude1")
        with patch.dict(os.environ, self.environment, clear=True):
            catalog = claude_catalog_environment(account_home, {model: model for model in models})
        return {**self.environment, **catalog}

    def test_publication_adds_the_message_reviewer_after_unit(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
        })
        environment = self.migration_claude_environment("opus")
        self.seed()
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            pure = models_registry.preview_role_migration(self.repo)
            published = models_registry.preview_role_migration(self.repo, publication=True)
            approved = self.repo / "config/models.conf"
            for profile, expected in (("codex:gpt-test:high, claude:opus:high", "claude:opus:high"),
                                      ("codex:gpt-test:high", "claude:opus:medium")):
                with self.subTest(profile=profile):
                    _ = self.write(approved, published.after.models.replace(
                        "message_review.reviewer=claude:opus:medium", f"message_review.reviewer={profile}", 1))
                    _ = self.git("add", str(approved))
                    _ = self.git("commit", "--quiet", "-m", "Set the message reviewer profile")
                    preview = models_registry.preview_role_migration(self.repo, publication=True)
                    self.assertEqual(preview.selections["message_review.reviewer"].profile.value(), expected)
        key = "message_review.reviewer"
        self.assertNotIn(key, registry_rows.parse_registry(pure.after.models)["roles"])
        self.assertIn("\nunit=claude:opus:xhigh\n\n# text: family:model:effort for one or both families\n" +
                      "message_review.reviewer=claude:opus:medium\n", published.after.models)
        self.assertEqual(published.selections[key].profile.value(), "claude:opus:medium")

    def test_role_migration_rejects_a_missing_named_window_before_publication_edits(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "compact_windows": {"unit.east/duplicate": "320000"},
        })
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["unit.east/duplicate"].compact_window, "320000")
            edit = registry_rows.RowChange("compact_windows", "unit.east/duplicate", "")
            changed = preview.after._replace(models=registry_rows.replay(preview.after.models, [edit], False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=changed),
                  patch.object(models_registry, "_migration_publication_edits") as approved,
                  self.assertRaisesRegex(ValueError, r"changed: unit\.east/duplicate\.compact_window")):
                _ = models_registry.preview_role_migration(self.repo, publication=True)
            approved.assert_not_called()

    def test_role_migration_preserves_installed_director_and_both_cli_hosts(self) -> None:
        registry = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"cli": None, "cli.interactive": "codex", "cli.merge_branch": "codex"},
        })
        cli = self.write(self.repo / "config/cli.conf", """\
# one of: claude, codex
family.west=claude
# agent: claude
interactive.claude.model=opus:high
# agent: codex
interactive.codex.model=gpt-test:high
# agent: codex
merge_branch.codex.model=gpt-test:high
# agent: claude
merge_branch.claude.model=opus:high
""")
        environment = self.migration_claude_environment("opus")
        self.seed()
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
        self.assertEqual(preview.selections["unit"].profile.value(), "claude:opus:xhigh")
        self.assertIn("+unit=claude:opus:xhigh", preview.diffs[models_registry.REGISTRY_PATH])
        for label, pair in (("legacy", preview.before), ("approved", preview.after)):
            configuration = models_registry.LaunchModelConfiguration(
                registry, pair.models, registry_rows.configuration_rows(pair.models),
                models_registry.CliConfiguration(cli, pair.cli), True)
            for host, family in (("east", "codex"), ("west", "claude")):
                with self.subTest(host=host, format=label):
                    self.assertEqual(models_registry.cli_family("interactive", configuration, host_name=host), family)

    def test_role_migration_on_a_private_copy_of_the_old_registry_is_idempotent(self) -> None:
        from scripts.accounts import accounts
        from scripts.review_links import accounts_page

        checkout = Path(__file__).resolve().parents[2]
        legacy = Path(__file__).with_name("fixtures") / "role_migration" / "legacy"
        registry, cli = (self.write(self.repo / path, (legacy / f"{path.name}.fixture").read_text(encoding="utf-8"))
                         for path in (Path(models_registry.REGISTRY_PATH), Path(models_registry.CLI_PATH)))
        installed = registry_rows.parse_registry(registry.read_text())
        cache = self.write(self.root / "models_cache.json", json.dumps({"models": [
            {"slug": slug, "visibility": "list"} for slug in installed["codex.agents"]]}))
        environment = self.migration_claude_environment("fable", "opus", "sonnet")
        environment["CODEX_MODELS_CACHE_FILE"] = str(cache)
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"units":"claude1"}')
        self.seed()

        def listed_worker_pairs() -> list[tuple[str, str, str, str]]:
            rows = subprocess.check_output(
                ["bash", "-c", 'source "$1"; agents_list_function direct', "list-worker-pairs",
                 str(checkout / "scripts/agents/models_config.sh")], text=True, timeout=TEST_HANG_GUARD_SECS,
                env={**environment, "CONF_DIR": str(registry.parent), "MODELS_CONFIG_TIER_ONLY": "1"})
            fields = (dict(token.split("=", 1) for token in row.split())
                      for row in rows.splitlines() if row.startswith("task=") and " active=yes " in row)
            return sorted((row["task"], row["family"], row["agent"], row["effort"]) for row in fields)

        with (patch.dict(os.environ, environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual((registry.read_text(), cli.read_text()), (preview.before.models, preview.before.cli))
            sections = registry_rows.parse_registry(preview.after.models)
            self.assertTrue({"assignments", "producer_defaults", "role_service_tiers", "direct.claude", "direct.codex",
                             "production.claude", "production.codex", "design_roles.codex"}.isdisjoint(sections))
            self.assertEqual(next(iter(sections)), "roles")
            self.assertNotIn("Family for CLI aliases", preview.after.models)
            self.assertIn("# Use auto or a token count from 100k to 1M.", preview.after.models)
            for key in sections["roles"]:
                address = registry_rows.parse_role_address(key)
                self.assertEqual(registry_rows.role_write_address(address, role_first=True, approved=True), ("roles", key))
            for role, window in installed.get("compact_windows", {}).items():
                self.assertEqual(sections["compact_windows"][role], window)
            reader_path = models_registry.registry_path()
            before_snapshot = models_registry.RegistryReadSnapshot(reader_path, preview.before.models)
            after_snapshot = models_registry.RegistryReadSnapshot(reader_path, preview.after.models)
            with before_snapshot.share():
                families = tuple(accounts.group_model_families(group) for group in ("producers", "showrunners", "units"))
            for pass_name, task in (("implement", "impl"), ("test", "test"), ("fix", "fix"), ("review", "review")):
                value = sections["roles"].get(f"worker.{pass_name}", sections["roles"]["worker"])
                profiles = models_registry.parse_role_profiles(value)
                self.assertEqual({profile.family: profile.model_pair() for profile in profiles},
                                 {family: installed[f"direct.{family}"][task] for family in ("claude", "codex")})
            self.assertEqual(models_registry.checked_compact_windows(preview.before.models),
                             models_registry.checked_compact_windows(preview.after.models))
            with after_snapshot.share():
                self.assertEqual(families, tuple(accounts.group_model_families(group)
                                                for group in ("producers", "showrunners", "units")))
            for models, section in ((preview.before.models, "design_roles.codex"), (preview.after.models, "roles")):
                markup = accounts_page._role_profiles(models, 1)  # pyright: ignore[reportPrivateUsage]
                for role in ("designer", "reviewer"):
                    key = f"{section}.design_reviewer" if section == "roles" and role == "reviewer" else f"{section}.{role}"
                    self.assertIn(f'title="{key}">codex:astra:xhigh</span>', markup)
            before_pairs = listed_worker_pairs()
            _ = registry.write_text(preview.after.models)
            _ = cli.write_text(preview.after.cli)
            self.assertEqual(len(before_pairs), 4)
            self.assertEqual(listed_worker_pairs(), before_pairs)
            _ = self.git("commit", "--quiet", "-am", "Migrate the fixture registry")
            second = models_registry.preview_role_migration(self.repo)
        expected = {
            "producer": ("claude:fable:medium", "", "383000"),
            "showrunner": ("claude:opus:high", "", "283800"),
            "unit": ("claude:opus:medium", "", "283800"),
            "designer": ("codex:gpt-6.2-astra:xhigh", "", ""),
            "reviewer": ("codex:gpt-6.2-astra:xhigh", "", ""),
            "cli.hand_made": ("claude:opus:high", "", ""),
            "cli.interactive": ("codex:gpt-6.2-sol:high", "", ""),
            "cli.merge_branch": ("codex:gpt-6-luna:high", "", ""),
        }
        for task in ("implement", "test", "fix", "review"):
            label = f"worker.{task}"
            expected[label] = expected[f"{label}@codex"] = ("codex:gpt-6.2-sol:high", "", "")
            effort = "xhigh" if task == "review" else "high"
            expected[f"{label}@claude"] = (f"claude:opus:{effort}", "", "")
        self.assertEqual({key: (selection.profile.value(), selection.tier, selection.compact_window)
                          for key, selection in preview.selections.items()}, expected)
        self.assertEqual(second.selections, preview.selections)
        self.assertEqual(second.before, preview.after)
        self.assertEqual(second.after, second.before)
        self.assertEqual(second.diffs, {models_registry.REGISTRY_PATH: "", models_registry.CLI_PATH: ""})

    def test_role_migration_refuses_a_changed_compact_window(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"}, "compact_windows": {"unit": "300000"},
        })
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            edit = registry_rows.RowChange("roles", "unit.compact_window", "unit.compact_window=400000")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: unit")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_losing_a_configured_alternate_role_model(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "production.codex": {"director": "gpt-test:high", "showrunner": "gpt-test:high"},
            "design_roles.claude": {"designer": "opus:high", "reviewer": "opus:high"},
        })
        _ = self.claude_account_fixture("claude1")
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"showrunners":"claude1"}')
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            edits = [registry_rows.RowChange("roles", role, f"{role}={profile}") for role, profile in (
                ("designer", "codex:gpt-test:high"), ("design_reviewer", "codex:gpt-test:high"),
                ("showrunner", "claude:opus:high"), ("unit", "claude:opus:xhigh"),
            )]
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, edits, False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: "
                                         + r"designer@claude, reviewer@claude, showrunner@codex, unit@codex")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_worker_settings_that_change_hold_scope(self) -> None:
        registry = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "roles": {"worker.implement.model": "claude:opus:high"},
        })
        self.seed()
        before = registry.read_bytes()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account"),
              self.assertRaisesRegex(ValueError, r"effective migration settings changed: worker\.implement")):
            _ = models_registry.preview_role_migration(self.repo)
        self.assertEqual(registry.read_bytes(), before)

    def test_role_migration_refuses_when_the_legacy_unit_launcher_refuses_codex(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"production.director": "codex"},
            "production.codex": {"director": "gpt-test:medium"},
            "roles": {"unit.model": "claude:opus:xhigh"},
        })
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account"),
              self.assertRaisesRegex(ValueError, r"unit directors launch only on claude; production\.director resolves to codex")):
            _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_a_change_to_the_producer_alias_target(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "production.claude": {"director": "sonnet:xhigh", "showrunner": "sonnet:high"},
            "direct.claude": {key: "sonnet:high" for key in ("impl", "test", "review", "fix")},
        })
        login = "producer@example.invalid"
        notes = self.root / "notes"
        _ = self.write(notes / "claude1.md", f"---\nlogin: {login}\n---\n")
        _ = self.write(self.home / ".claude1/.claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"producers":"claude1"}')
        self.seed()
        with (patch.dict(os.environ, {**self.environment, "AGENT_NOTES_DIR": str(notes)}, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["producer"].profile.value(), "claude:opus:high")
            edit = registry_rows.RowChange("claude.families", "opus", "opus=sonnet")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, "effective migration settings changed: producer")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_a_change_for_each_role_and_cli_task(self) -> None:
        registry = write_registry(self.repo / "config/models.conf", {"producer_defaults": {"model": "claude:opus:high"}})
        _ = self.write(self.repo / "config/cli.conf", """\
# agent: codex
interactive.codex.model=gpt-test:high
# agent: codex
merge_branch.codex.model=gpt-test:high
# agent: claude
hand_made.claude.model=opus:high
# one of: units, showrunners, producers
hand_made.claude.role=units
""")
        _ = self.claude_account_fixture("claude1")
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"units":"claude1"}')
        self.seed()
        before = registry.read_text()
        baseline = models_registry._role_migration_candidate(  # pyright: ignore[reportPrivateUsage]
            models_registry.ConfigurationPair(before, (self.repo / models_registry.CLI_PATH).read_text()))
        changes = {
            "producer.model": "claude:opus:max", "showrunner.model": "claude:opus:max", "unit.model": "claude:opus:high",
            "designer.model": "codex:gpt-test:medium", "reviewer.model": "codex:gpt-test:medium",
            "worker.implement.model": "codex:gpt-test:medium", "worker.test.model": "codex:gpt-test:medium",
            "worker.review.model": "codex:gpt-test:medium", "worker.fix.model": "codex:gpt-test:medium",
        }
        with patch.dict(os.environ, self.environment, clear=True):
            for key, profile in changes.items():
                role = key.removesuffix(".model")
                edit = registry_rows.RowChange("roles", key, f"{key}={profile}")
                after = baseline._replace(models=registry_rows.replay(baseline.models, registry_rows.approved_role_edits([edit]), False))
                with (self.subTest(role=role), patch.object(models_registry, "_role_migration_candidate", return_value=after),
                      self.assertRaisesRegex(ValueError, rf"effective migration settings changed: {re.escape(role)}")):
                    _ = models_registry.preview_role_migration(self.repo)
            for task, family, model in (("interactive", "codex", "gpt-test"), ("merge_branch", "codex", "gpt-test"),
                                        ("hand_made", "claude", "opus")):
                key = f"{task}.{family}.model"
                after = baseline._replace(cli=baseline.cli.replace(f"{key}={model}:high", f"{key}={model}:medium"))
                with (self.subTest(task=task), patch.object(models_registry, "_role_migration_candidate", return_value=after),
                      self.assertRaisesRegex(ValueError, rf"effective migration settings changed: cli\.{task}")):
                    _ = models_registry.preview_role_migration(self.repo)
        self.assertEqual(registry.read_text(), before)

    def test_role_migration_refuses_a_pin_older_than_the_local_catalog(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "direct.codex": {"impl": "sol:high"},
            "codex.agents": {"gpt-6.2-sol": "high", "gpt-6.3-sol": "high"},
            "codex.families": {"sol": "gpt-6.2-sol"},
        })
        cache = self.write(self.root / "models_cache.json", json.dumps({"models": [
            {"slug": slug, "visibility": "list"} for slug in ("gpt-6.2-sol", "gpt-6.3-sol")]}))
        self.seed()
        with (patch.dict(os.environ, {**self.environment, "CODEX_MODELS_CACHE_FILE": str(cache)}, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["worker.implement"].profile.value(), "codex:gpt-6.3-sol:high")
            key = "worker.implement.model"
            edit = registry_rows.RowChange("roles", key, f"{key}=codex:gpt-6.2-sol:high")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: worker\.implement")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_a_changed_dormant_unit_tier(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "production.options": {"codex_service_tier.director": "flex"},
        })
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["unit"].profile.family, "claude")
            self.assertEqual(preview.selections["unit"].tier, "flex")
            edit = registry_rows.RowChange("roles", "unit.service_tier", "unit.service_tier=fast")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, "effective migration settings changed: unit")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_a_change_to_a_claude_cli_alias_target(self) -> None:
        from scripts.accounts import role_map

        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"cli": "claude"},
        })
        _ = self.write(self.repo / "config/cli.conf", "# agent: claude\ninteractive.claude.model=opus:high\n")
        account_home = self.home / ".claude1"
        catalog = claude_catalog_environment(account_home, {"opus": "sonnet"})
        notes = self.root / "notes"
        login = "cli@example.invalid"
        _ = self.write(account_home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
        _ = self.write(notes / "claude1.md", f"---\nlogin: {login}\n---\n")
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"showrunners":"claude1"}')
        self.seed()
        environment = {**self.environment, "PATH": catalog["PATH"], "AGENT_NOTES_DIR": str(notes)}
        _ = environment.pop("CLAUDE_CONFIG_DIR", None)
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["cli.interactive"].profile.value(), "claude:sonnet:high")
            edit = registry_rows.RowChange("claude.families", "opus", "")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: cli\.interactive")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_uses_the_held_role_account_for_claude_aliases(self) -> None:
        from scripts.accounts import role_map

        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"cli": "claude", "design_roles": "claude"},
            "design_roles.claude": {"designer": "opus:high", "reviewer": "opus:high"},
            "design_roles.codex": ExactRows({}),
        })
        _ = self.write(self.repo / "config/cli.conf", "# agent: claude\ninteractive.claude.model=opus:high\n")
        notes = self.root / "notes"
        caller, held = self.home / ".claude1", self.home / ".claude2"
        for home in (caller, held):
            label = home.name.removeprefix(".")
            login = f"{label}@example.invalid"
            _ = self.write(home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
            _ = self.write(notes / f"{label}.md", f"---\nlogin: {login}\n---\n")
        _ = claude_catalog_environment(held, {"opus": "opus"})
        catalog = claude_catalog_environment(caller, {"opus": "sonnet"})
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"showrunners":"claude2"}')
        self.seed()
        environment = {**self.environment, **catalog, "AGENT_NOTES_DIR": str(notes)}
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["cli.interactive"].profile.value(), "claude:sonnet:high")
            for role in ("designer", "reviewer"):
                with self.subTest(role=role):
                    self.assertEqual(preview.selections[role].profile.value(), "claude:opus:high")
                    key = f"{role}.model"
                    edit = registry_rows.RowChange("roles", key, f"{key}=claude:sonnet:high")
                    after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
                    with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                          self.assertRaisesRegex(ValueError, rf"effective migration settings changed: {role}")):
                        _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_uses_live_design_pins_and_omits_test_design_pins(self) -> None:
        from scripts.accounts import moves, role_map

        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"design_roles": "claude"},
            "design_roles.claude": {"designer": "opus:high", "reviewer": "opus:high"},
            "design_roles.codex": ExactRows({}),
        })
        group = self.claude_account_fixture("claude1")
        pinned = self.claude_account_fixture("claude2")
        catalog = claude_catalog_environment(group, {"opus": "sonnet"})
        _ = claude_catalog_environment(pinned, {"opus": "opus"})
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"),
                       '{"showrunners":"claude1","test":{"claude":"claude2"}}')
        self.seed()
        designer = staff.StaffId("i1716-pinned-designer")
        reviewer = staff.StaffId("i1716-pinned-reviewer")
        live_designer = staff.StaffId("fixture-pinned-designer")
        live_reviewer = staff.StaffId("fixture-pinned-reviewer")
        record = staff.StaffSnapshot((
            staff.StaffRow(designer, "test_worker", designer, staff.StaffRoot(), current_session=designer,
                           role=staff.KnownWorkerRole("astra-designer")),
            staff.StaffRow(reviewer, "test_worker", reviewer, staff.StaffRoot(), current_session=reviewer,
                           role=staff.KnownWorkerRole("astra-reviewer")),
            staff.StaffRow(live_designer, "worker", live_designer, staff.StaffRoot(), current_session=live_designer,
                           role=staff.KnownWorkerRole("astra-designer")),
            staff.StaffRow(live_reviewer, "worker", live_reviewer, staff.StaffRoot(), current_session=live_reviewer,
                           role=staff.KnownWorkerRole("astra-reviewer")),
        ))
        with (patch.dict(os.environ, {**self.environment, **catalog}, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            for identity in (designer, reviewer):
                self.assertTrue(moves.pin_member(identity, "showrunners", "claude2", test_pin=True))
            for identity in (live_designer, live_reviewer):
                self.assertTrue(moves.pin_member(identity, "showrunners", "claude2", test_pin=False))
            preview = models_registry.preview_role_migration(self.repo)
            for role, identity, live in (("designer", designer, live_designer), ("reviewer", reviewer, live_reviewer)):
                with self.subTest(role=role):
                    self.assertEqual(preview.selections[role].profile.value(), "claude:sonnet:high")
                    self.assertNotIn(f"{role}@{identity}", preview.selections)
                    label = f"{role}@{live}"
                    self.assertEqual(preview.selections[label].profile.value(), "claude:opus:high")
                    key = f"{role}.model"
                    edit = registry_rows.RowChange("roles", key, f"{key}=claude:sonnet:high")
                    after = preview.after._replace(models=registry_rows.replay(
                        preview.after.models, registry_rows.approved_role_edits([edit]), False))
                    with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                          self.assertRaisesRegex(ValueError, rf"effective migration settings changed: {label}$")):
                        _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_alias_changes_visible_on_pinned_accounts(self) -> None:
        from scripts.accounts import moves, role_map

        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "production.claude": {"director": "unit-opus:xhigh"},
            "direct.claude": {"test": "worker-opus:high"},
            "claude.agents": {"unit-opus": "xhigh", "worker-opus": "high"},
            "claude.families": {"unit-opus": "opus", "worker-opus": "opus"},
        })
        group = self.claude_account_fixture("claude1")
        pinned = self.claude_account_fixture("claude2")
        catalog = claude_catalog_environment(group, {"unit-opus": "opus", "worker-opus": "opus"})
        _ = claude_catalog_environment(pinned, {"unit-opus": "sonnet", "worker-opus": "sonnet"})
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"units":"claude1","showrunners":"claude1"}')
        self.seed()
        unit = staff.StaffId("fixture-pinned-unit")
        worker = staff.StaffId("fixture-pinned-worker")
        record = staff.StaffSnapshot((
            staff.StaffRow(unit, "unit", unit, staff.StaffRoot(), current_session=unit),
            staff.StaffRow(worker, "worker", worker, staff.ReportsTo(unit), current_session=worker,
                           role=staff.KnownWorkerRole("test")),
        ))
        with (patch.dict(os.environ, {**self.environment, **catalog}, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            self.assertTrue(moves.pin_member(unit, "units", "claude2", test_pin=False))
            self.assertTrue(moves.pin_member(worker, "showrunners", "claude2", test_pin=False))
            preview = models_registry.preview_role_migration(self.repo)
            cases = (
                ("unit", unit, registry_rows.RowChange("roles", "unit.model", "unit.model=claude:opus:xhigh")),
                ("worker.test@claude", worker, registry_rows.RowChange("roles", "worker.test", "worker.test=codex:gpt-test:high, claude:opus:high")),
            )
            for label, identity, edit in cases:
                with self.subTest(label=label):
                    member = f"{label}@{identity}"
                    self.assertEqual(preview.selections[label].profile.model, "opus")
                    self.assertEqual(preview.selections[member].profile.model, "sonnet")
                    after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
                    with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                          self.assertRaisesRegex(ValueError, rf"effective migration settings changed: {re.escape(member)}$")):
                        _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_resolves_the_hand_made_alias_on_its_configured_account(self) -> None:
        from scripts.accounts import role_map

        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "claude.agents": {"check-model": "high"},
            "claude.families": {"check-model": "opus"},
        })
        _ = self.write(self.repo / "config/cli.conf", """\
# agent: claude
hand_made.claude.model=check-model:high
# one of: units, showrunners, producers
hand_made.claude.role=units
hand_made.claude.role.west=producers
""")
        caller = self.claude_account_fixture("claude1")
        check = self.claude_account_fixture("claude2")
        catalog = claude_catalog_environment(caller, {"check-model": "sonnet"})
        _ = claude_catalog_environment(check, {"opus": "opus"})
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"),
                       '{"units":"claude2","showrunners":"claude2","producers":"claude1"}')
        self.seed()
        with (patch.dict(os.environ, {**self.environment, **catalog}, clear=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["cli.hand_made"].profile.value(), "claude:opus:high")
            self.assertEqual(preview.selections["cli.hand_made@west"].profile.value(), "claude:sonnet:high")
            edit = registry_rows.RowChange("claude.families", "check-model", "check-model=sonnet")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: cli\.hand_made$")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_a_changed_pacer_default_with_equal_pass_tiers(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "direct.options": {"codex_service_tier": "fast", **{
                f"codex_service_tier.{key}": "flex" for key in ("impl", "test", "review", "fix")}},
            "role_service_tiers": {"worker": "flex"},
        })
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account"),
              self.assertRaisesRegex(ValueError, "effective migration settings changed: the pacer's worker default tier")):
            _ = models_registry.preview_role_migration(self.repo)

    def _single_host_migration_fixture(self) -> list[str]:
        config = self.repo / "config"
        _ = write_registry(config / "models.conf", {"producer_defaults": {"model": "claude:opus:high"}})
        _ = self.write(config / "machines.conf", """\
aliases=natedev mac
natedev.platform=linux
natedev.hosts=natedev
mac.platform=darwin
mac.hosts=mac-fixture.local
""")
        self.seed()
        self.environment.update(CONF_DIR=str(config), XDG_STATE_HOME=str(self.home / "state"))
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())))
        _ = self.enterContext(patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account"))
        with patch.dict(os.environ, self.environment, clear=True):
            preview = models_registry.preview_role_migration(self.repo, publication=True)
        models_hash, cli_hash = preview.after.hashes
        proof = self.write(self.root / "proof.json", json.dumps([{
            "host": "natedev", "reader_revision": preview.parent, "models_hash": models_hash, "cli_hash": cli_hash,
            "checks": sorted(models_registry.MIGRATION_HOST_CHECKS),
        }]))
        return ["migration-publish", "--migration-id", "fixture-migration", "--migration-proof", str(proof)]

    def test_migration_publishes_with_a_natedev_proof_and_records_the_mac_as_pending(self) -> None:
        publish = self._single_host_migration_fixture()
        git_dir = self.repo / ".git"
        for hosts in ([], ["--hosts", ""], ["--hosts", "natedev,mac"]):
            with self.subTest(hosts=hosts):
                rejected = invoke_cli(models_registry, models_registry.main, [*publish, *hosts], self.environment, self.repo)
                self.assertEqual(rejected.returncode, 1, rejected.stderr)
                self.assertEqual(list(git_dir.glob("role-migration-*.json")), [])
        result = invoke_cli(models_registry, models_registry.main, [*publish, "--hosts", "natedev"], self.environment, self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        (journal,) = git_dir.glob("role-migration-*.json")
        entry = models_registry.MigrationJournalEntry.read(journal)
        assert entry is not None
        self.assertEqual(entry.pending_hosts, ("mac",))
        self.assertEqual(entry.target_commit, self.git("rev-parse", "origin/main").stdout.strip())
        self.assertEqual(entry.target_commit, result.stdout.strip())

    def test_migration_reconcile_receipt_clears_the_pending_mac(self) -> None:
        publish = self._single_host_migration_fixture()
        mac = self.root / "mac"
        _ = self.git("clone", "--quiet", "--branch", "main", str(self.remote), str(mac))
        publish += ["--hosts", "natedev"]
        result = invoke_cli(models_registry, models_registry.main, publish, self.environment, self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        revision = result.stdout.strip()
        (journal,) = (self.repo / ".git").glob("role-migration-*.json")
        mac_environment = {**self.environment, "CONF_DIR": str(mac / "config"), "XDG_STATE_HOME": str(self.root / "mac-state")}
        delivered = invoke_cli(models_registry, models_registry.main,
                               ["migration-reconcile", "--migration-target", revision, "--host", "mac-fixture.local"],
                               mac_environment, mac)
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        pending = models_registry.MigrationJournalEntry.read(journal)
        assert pending is not None
        self.assertEqual(pending.pending_hosts, ("mac",))
        receipt = self.write(self.root / "mac-receipt.json", delivered.stdout)
        imported = invoke_cli(models_registry, models_registry.main, ["migration-reconcile", "--migration-proof", str(receipt)],
                              self.environment, self.repo)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        retry = invoke_cli(models_registry, models_registry.main, publish, self.environment, self.repo)
        self.assertEqual((retry.returncode, retry.stdout.strip()), (0, revision), retry.stderr)
        recorded = models_registry.MigrationJournalEntry.read(journal)
        assert recorded is not None
        self.assertEqual(recorded, pending._replace(pending_hosts=()))

    def test_migration_receipt_uses_the_same_local_catalog_as_preview(self) -> None:
        registry = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "codex.agents": {"gpt-6.2-sol": "high", "gpt-6.3-sol": "high"},
            "codex.families": {"sol": "gpt-6.2-sol"},
        })
        cli = self.write(self.repo / "config/cli.conf", "# agent: codex\ninteractive.codex.model=sol:high\n")
        cache = self.write(self.root / "models_cache.json", json.dumps({"models": [
            {"slug": slug, "visibility": "list"} for slug in ("gpt-6.2-sol", "gpt-6.3-sol")]}))
        self.seed()
        environment = {**self.environment, "CODEX_MODELS_CACHE_FILE": str(cache), "XDG_STATE_HOME": str(self.home / "state")}
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            _ = self.write(registry, preview.after.models)
            _ = self.write(cli, preview.after.cli)
            _ = self.git("commit", "-qam", "Install the migration fixture")
            receipt = models_registry.reconcile_role_migration(self.repo, "HEAD", "fixture-east")
        selection = receipt.cli_selections["cli.interactive"]
        self.assertEqual(selection, preview.selections["cli.interactive"])
        self.assertEqual(selection.profile.value(), "codex:gpt-6.3-sol:high")

    def test_role_migration_allows_an_unchanged_missing_worker_alternate(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "direct.claude": {"test": None},
        })
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["worker.test"].profile.family, "codex")
            self.assertNotIn("worker.test@claude", preview.selections)
            edit = registry_rows.RowChange("roles", "worker.test", "worker.test=codex:gpt-test:high, claude:opus:high")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: worker\.test@claude")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_resolves_a_worker_alternate_with_native_effort(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "direct.claude": {"test": "opus"},
        })
        environment = self.migration_claude_environment("opus", "sonnet")
        self.seed()
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            alternate = preview.selections["worker.test@claude"]
            self.assertEqual(alternate.profile.value(), "claude:opus:")
            self.assertIsInstance(alternate.profile.effort, models_registry.NativeDefaultEffort)
            edit = registry_rows.RowChange("roles", "worker.test", "worker.test=codex:gpt-test:high, claude:sonnet:")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: worker\.test@claude$")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_preserves_the_inherited_tier_for_a_named_worker(self) -> None:
        worker_id = staff.StaffId("i1716-registry-9-tier-worker")
        unit_id = staff.StaffId("i1716-registry-9-tier-unit")
        record = staff.StaffSnapshot((
            staff.StaffRow(unit_id, "unit", unit_id, staff.StaffRoot(), current_session=unit_id),
            staff.StaffRow(worker_id, "worker", worker_id, staff.ReportsTo(unit_id), current_session=worker_id,
                           role=staff.KnownWorkerRole("impl")),
        ))
        for section, key, tier in (("direct.options", "codex_service_tier", "fast"),
                                   ("role_service_tiers", "worker", "flex")):
            with self.subTest(section=section):
                registry = write_registry(self.repo / "config/models.conf", {
                    "producer_defaults": {"model": "claude:opus:high"},
                    "assignments": {"direct": "codex"},
                    "direct.codex": {"impl": "gpt-test:high"},
                    "roles": {f"worker.{worker_id}.model": "codex:gpt-test:high"},
                    section: {key: tier},
                })
                self.seed()
                with (patch.dict(os.environ, self.environment, clear=True),
                      patch.object(staff, "local_snapshot", return_value=record),
                      patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
                    preview = models_registry.preview_role_migration(self.repo)
                for name in ("implement", "test", "fix", "review"):
                    self.assertEqual(preview.selections[f"worker.{name}"].tier, tier, name)
                    self.assertEqual(preview.selections[f"worker.{worker_id}.{name}"].tier, tier, name)
                self.assertIn(f"+worker={tier}", preview.diffs[models_registry.REGISTRY_PATH])
                self.assertEqual(registry.read_text(), preview.before.models)

    def test_role_migration_refuses_a_named_worker_tier_without_a_named_model(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {"producer_defaults": {"model": "claude:opus:high"}})
        _ = self.write(self.home / ".codex/config.toml", 'service_tier = "flex"\n')
        self.seed()
        worker_id = staff.StaffId("i1716-registry-6-tier-only-worker")
        unit_id = staff.StaffId("i1716-registry-6-tier-only-unit")
        record = staff.StaffSnapshot((
            staff.StaffRow(unit_id, "unit", unit_id, staff.StaffRoot(), current_session=unit_id),
            staff.StaffRow(worker_id, "worker", worker_id, staff.ReportsTo(unit_id), current_session=worker_id,
                           role=staff.KnownWorkerRole("impl")),
        ))
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            self.assertEqual(preview.selections["worker.implement"].tier, "")
            key = f"worker.{worker_id}.service_tier"
            edit = registry_rows.RowChange("roles", key, f"{key}=fast")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, "effective migration settings changed:") as refusal):
                _ = models_registry.preview_role_migration(self.repo)
            self.assertIn(f"worker.{worker_id}.service_tier", str(refusal.exception))

    def test_role_migration_preserves_dormant_named_worker_tiers_with_claude_passes(self) -> None:
        worker = staff.StaffId("i1716-dormant-worker")
        row = staff.StaffRow(worker, "worker", worker, staff.StaffRoot(), current_session=worker,
                             role=staff.KnownWorkerRole("impl"))
        for saved in (None, "flex"):
            with self.subTest(saved=saved):
                _ = write_registry(self.repo / "config/models.conf", {
                    "producer_defaults": {"model": "claude:opus:high"},
                    "assignments": {"direct": "claude"},
                    "role_service_tiers": {f"worker.{worker}": saved},
                })
                self.seed()
                with (patch.dict(os.environ, self.environment, clear=True),
                      patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
                    preview = models_registry.preview_role_migration(self.repo)
                    if saved:
                        self.assertEqual(preview.selections[f"worker.{worker}.implement"].tier, saved)
                        self.assertIn(f"+worker.{worker}={saved}", preview.diffs[models_registry.REGISTRY_PATH])
                    key = f"worker.{worker}.service_tier"
                    edit = registry_rows.RowChange("roles", key, f"{key}=fast")
                    after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
                    with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                          self.assertRaisesRegex(ValueError, "effective migration settings changed:") as refusal):
                        _ = models_registry.preview_role_migration(self.repo)
                    self.assertIn(f"worker.{worker}.service_tier", str(refusal.exception))

    def test_role_migration_refuses_a_named_reviewer_tier_without_a_named_model(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {"producer_defaults": {"model": "claude:opus:high"}})
        self.seed()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(models_registry, "_migration_worker_hold_account", return_value="fixture-account")):
            preview = models_registry.preview_role_migration(self.repo)
            key = "reviewer.layout.service_tier"
            edit = registry_rows.RowChange("roles", key, f"{key}=fast")
            after = preview.after._replace(models=registry_rows.replay(preview.after.models, registry_rows.approved_role_edits([edit]), False))
            with (patch.object(models_registry, "_role_migration_candidate", return_value=after),
                  self.assertRaisesRegex(ValueError, r"effective migration settings changed: reviewer\.layout")):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_refuses_a_changed_worker_hold_account(self) -> None:
        registry = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"direct.review": "claude"},
        })
        self.seed()
        worker_id = staff.StaffId("i1716-00e4a339-6-hold-worker")
        unit_id = staff.StaffId("i1716-00e4a339-6-hold-unit")
        record = staff.StaffSnapshot((
            staff.StaffRow(unit_id, "unit", unit_id, staff.StaffRoot(), current_session=unit_id),
            staff.StaffRow(worker_id, "worker", worker_id, staff.ReportsTo(unit_id), current_session=worker_id,
                           role=staff.KnownWorkerRole("impl")),
        ))

        def hold_account(settings: models_registry.LaunchSettings, row: staff.StaffRow | None, *, canonical: bool) -> str:
            if settings.kind == "codex":
                return "codex1"
            return "claude2" if canonical and row is not None and row.kind == "worker" else "claude1"

        before = registry.read_bytes()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(models_registry, "_migration_worker_hold_account", side_effect=hold_account),
              self.assertRaisesRegex(ValueError, rf"worker hold settings changed: worker\.{worker_id}\.review")):
            _ = models_registry.preview_role_migration(self.repo)
        self.assertEqual(registry.read_bytes(), before)

    def test_role_migration_uses_the_directors_claude_account_for_legacy_holds(self) -> None:
        from scripts.accounts import moves, role_map

        registry = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"direct": "claude"},
        })
        self.seed()
        director_id = staff.StaffId("i1716-00e4a339-6-account-director")
        worker_id = staff.StaffId("i1716-00e4a339-6-account-worker")
        claude1, claude2 = self.home / ".claude1", self.home / ".claude2"
        notes = self.root / "notes"
        for home in (claude1, claude2):
            label = home.name.removeprefix(".")
            login = f"{label}@example.invalid"
            _ = self.write(home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
            _ = self.write(notes / f"{label}.md", f"---\nlogin: {login}\n---\n")
        director = staff.StaffRow(director_id, "unit", director_id, staff.StaffRoot(),
                                  current_session=director_id, home=staff.SessionHome(claude2))
        worker = staff.StaffRow(worker_id, "worker", worker_id, staff.ReportsTo(director_id),
                                current_session=worker_id, role=staff.KnownWorkerRole("impl"))
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"showrunners":"claude2"}')
        environment = {**self.environment, "CLAUDE_CONFIG_DIR": str(claude2), "AGENT_NOTES_DIR": str(notes)}

        before = registry.read_bytes()
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot") as record):
            record.return_value = staff.StaffSnapshot((director, replace(worker, name="fixture-live-worker")))
            expected = models_registry.preview_role_migration(self.repo)
            record.return_value = staff.StaffSnapshot((director, worker))
            self.assertEqual(models_registry.preview_role_migration(self.repo), expected)
            moved_director = replace(director, home=staff.SessionHome(claude1))
            record.return_value = staff.StaffSnapshot((moved_director, worker))
            with self.assertRaisesRegex(ValueError,
                                        rf"worker hold settings changed: unit\.{director_id}\.worker\.implement"):
                _ = models_registry.preview_role_migration(self.repo)
            pinned_worker = replace(worker, home=staff.SessionHome(claude1))
            _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"),
                           '{"showrunners":"claude2","test":{"claude":"claude1"}}')
            record.return_value = staff.StaffSnapshot((director,))
            without_worker = models_registry.preview_role_migration(self.repo)
            record.return_value = staff.StaffSnapshot((director, replace(pinned_worker, kind="test_worker")))
            self.assertTrue(moves.pin_member(worker_id, "showrunners", "claude1", test_pin=True))
            self.assertEqual(models_registry.preview_role_migration(self.repo), without_worker)
            record.return_value = staff.StaffSnapshot((director, pinned_worker))
            self.assertTrue(moves.pin_member(worker_id, "showrunners", "claude1", test_pin=False))
            with self.assertRaisesRegex(ValueError, rf"worker hold settings changed: worker\.{worker_id}\.implement"):
                _ = models_registry.preview_role_migration(self.repo)
        self.assertEqual(registry.read_bytes(), before)

    def test_role_migration_preserves_the_callers_hold_when_the_director_has_no_home(self) -> None:
        from scripts.accounts import role_map
        from scripts.herdr import worker_panes

        _ = write_registry(self.repo / "config/models.conf", {
            "producer_defaults": {"model": "claude:opus:high"},
            "assignments": {"direct": "claude"},
        })
        self.seed()
        director_id = staff.StaffId("i1716-00e4a339-6-caller-director")
        worker_id = staff.StaffId("i1716-00e4a339-6-caller-worker")
        director = staff.StaffRow(director_id, "unit", director_id, staff.StaffRoot(), current_session=director_id)
        worker = staff.StaffRow(worker_id, "worker", worker_id, staff.ReportsTo(director_id),
                                current_session=worker_id, role=staff.KnownWorkerRole("impl"))
        notes = self.root / "notes"
        for label in ("claude1", "claude2"):
            login = f"{label}@example.invalid"
            _ = self.write(self.home / f".{label}/.claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
            _ = self.write(notes / f"{label}.md", f"---\nlogin: {login}\n---\n")
        state = self.home / "state"
        _ = self.write(state / "holds.json", json.dumps([{
            "id": "fixture", "scope": "account:claude2", "quote": "Hold the fixture account", "source": "fixture",
            "verified_date": "2026-01-01", "start": "2026-01-01T00:00:00Z", "end": "2099-01-01T00:00:00Z",
        }]))
        _ = self.write(checked_groups_file(self.home / ".local/state/accounts/groups.json"), '{"showrunners":"claude1"}')
        environment = {**self.environment, "CLAUDE_CONFIG_DIR": str(self.home / ".claude2"),
                       "AGENT_NOTES_DIR": str(notes), "XDG_STATE_HOME": str(state)}
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((director, worker)))):
            hold = worker_panes.start_hold(lambda: "claude")
            self.assertIsNotNone(hold)
            assert hold is not None
            self.assertEqual(hold.scope, "account:claude2")
            with self.assertRaisesRegex(ValueError, rf"worker hold settings changed: .*unit\.{director_id}\.worker\.implement"):
                _ = models_registry.preview_role_migration(self.repo)

    def test_role_migration_uses_the_codex_group_and_refuses_unavailable_local_pins(self) -> None:
        from scripts.accounts import role_map, worker_names
        from scripts.whoami.account_test_support import write_codex_auth

        _ = write_registry(self.repo / "config/models.conf", {"producer_defaults": {"model": "claude:opus:high"}})
        self.seed()
        worker_id = staff.StaffId("i1716-00e4a339-6-codex-hold-worker")
        group_home, saved_home = self.home / ".codex1", self.home / ".codex2"
        notes = self.root / "notes"
        for home in (group_home, saved_home):
            home.mkdir()
            label = home.name.removeprefix(".")
            login = f"{label}@example.invalid"
            write_codex_auth(home, login)
            _ = self.write(notes / f"{label}.md", f"---\nlogin: {login}\n---\n")
        accounts = worker_names.migrated_accounts_state(self.home).file
        _ = self.write(accounts, '{"workers":"codex1"}')
        routes = role_map.RoleMap({}, "codex1")
        _ = self.write(accounts.with_name("role_map_cache.json"),
                       json.dumps({"at": "2026-12-07T00:00:00Z", "map": json.loads(role_map.encode_role_map(routes))}))
        row = staff.StaffRow(worker_id, "worker", "fixture-live-worker", staff.StaffRoot(), current_session=worker_id,
                             home=staff.SessionHome(saved_home), role=staff.KnownWorkerRole("impl"))
        environment = {**self.environment, "AGENT_NOTES_DIR": str(notes)}
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("preview attempted SSH")),
              patch.object(role_map, "is_role_map_host", return_value=True) as authority):
            _ = models_registry.preview_role_migration(self.repo)
            authority.return_value = False
            with self.assertRaisesRegex(ValueError, rf"{worker_id}: worker account pins are unavailable locally"):
                _ = models_registry.preview_role_migration(self.repo)

    def test_cli_tier_ignores_dormant_registry_rows(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {
            "cli.options": {"codex_service_tier": "flex", "codex_service_tier.merge_branch": "fast"},
        })
        cli = self.write(path.with_name("cli.conf"), "# one of: claude, codex\nfamily=codex\n")
        environment = {**self.environment, "CONF_DIR": str(path.parent), "MODELS_CONFIG_FILE": str(path)}
        for cli_tier, active in (("", ""), ("# one of: default, flex, fast\nmerge_branch.codex.service_tier=flex\n", "flex")):
            with self.subTest(active=active):
                _ = self.write(cli, "# one of: claude, codex\nfamily=codex\n" + cli_tier)
                for task, tier in (("interactive", ""), ("merge_branch", active)):
                    result = invoke_cli(models_registry, models_registry.main, ["cli-tier", "--task", task],
                                        environment, self.repo)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertEqual(result.stdout.strip(), tier)

    def test_pilot_commit_keeps_pending_rows_and_checks_the_retirement_revision(self) -> None:
        name = f"i1716-{uuid4().hex}-9-pilot"
        parent_id, control_id = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        parent = staff.StaffRow(parent_id, "test_showrunner", name + "-parent", staff.STAFF_ROOT,
                                current_session=parent_id)
        control = staff.StaffRow(control_id, "unit", "fixture-control", staff.ReportsTo(parent_id),
                                 current_session=control_id)
        record = staff.StaffSnapshot((parent, control))
        owner = models_registry.prospective_unit_owner(name, parent_id, uuid4().hex, record)
        pilot = models_registry.parse_role_profile("codex:astra:xhigh")
        path = write_registry(self.repo / "config/models.conf", {
            "roles": {"unit.model": "claude:opus:high", "showrunner.model": "claude:opus:high"},
        })
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        _ = write_registry(path, {"roles": {"showrunner.model": "claude:sonnet:high"}}, update=True)
        _ = self.git("commit", "-qam", "Change the showrunner default")
        peer = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", original)
        local = path.read_text()
        draft = registry_text({"roles": {"designer.model": "codex:gpt-test:medium"}}, base_text=local)
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path):
            with patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "later"}):
                pending = models_registry.save_registry(path, local, draft, "Save an unrelated draft")
            self.assertEqual(pending.publication, models_registry.RegistryPublication.DEFERRED)
            snapshot = models_registry.preview_snapshot()
            control_owner = models_registry.resolve_profile_owner("unit", control.id, record)
            control_before = models_registry.resolve_owned_profile(control_owner, snapshot)
            edit = models_registry.prepare_profile_edit("unit", owner, "", snapshot, pilot)
            _ = self.git("push", "-q", "origin", f"{peer}:main")
            saved = models_registry.apply_pilot_profile_edit(edit, lambda: owner)
            self.assertEqual(saved.publication, models_registry.RegistryPublication.SHARED, saved.detail)
            tip = self.git("--git-dir", str(self.remote), "rev-parse", "main").stdout.strip()
            self.assertEqual(saved.commit_id, tip)
            self.assertEqual(self.git("rev-parse", f"{tip}^").stdout.strip(), peer)
            shared = self.git("show", f"{tip}:config/models.conf").stdout
            prior = self.git("show", f"{peer}:config/models.conf").stdout
            self.assertEqual(registry_rows.changes(prior, shared),
                             [registry_rows.RowChange("roles", owner.key, f"{owner.key}={pilot.value()}")])
            self.assertEqual(registry_rows.values(path.read_text())["roles", "designer.model"], "codex:gpt-test:medium")
            control_after = models_registry.resolve_owned_profile(control_owner, models_registry.preview_snapshot())
            self.assertEqual((control_after.key, control_after.triple), (control_before.key, control_before.triple))
            self.assertEqual(control_after.triple.value(), "claude:opus:high")

            with main_push_lock.merge_lock(self.repo, "pilot-registry-test"):
                retry = models_registry.apply_pilot_profile_edit(edit, lambda: owner)
                self.assertEqual(retry.publication, models_registry.RegistryPublication.DEFERRED)
                self.assertIn("merge", retry.detail)
                self.assertEqual(retry.commit_id, tip)
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").stdout.strip(), tip)

            pilot_id = staff.StaffId(str(uuid4()))
            enrolled = staff.StaffRow(pilot_id, "test_unit", name, staff.ReportsTo(parent_id), current_session=pilot_id)
            enrolled_owner = models_registry.resolve_profile_owner("unit", pilot_id, staff.StaffSnapshot((*record.rows, enrolled)))
            retire = models_registry.prepare_profile_edit(
                "unit", enrolled_owner, "", models_registry.preview_snapshot(), models_registry.RemoveProfileOverride(owner.key))
            changed = models_registry.prepare_profile_edit("unit", enrolled_owner, "", models_registry.preview_snapshot(),
                                                           models_registry.parse_role_profile("codex:astra:high"))
            other = models_registry.apply_profile_edit(changed, enrolled_owner)
            self.assertEqual(other.publication, models_registry.RegistryPublication.SHARED, other.detail)
            before = path.read_bytes(), self.git("--git-dir", str(self.remote), "rev-parse", "main").stdout
            with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
                _ = models_registry.apply_profile_edit(retire, enrolled_owner)
            self.assertEqual((path.read_bytes(), self.git("--git-dir", str(self.remote), "rev-parse", "main").stdout), before)

    def test_role_store_refuses_a_named_row_for_a_live_role(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {"roles": {"unit.model": "claude:opus:high"}})
        self.seed()
        before = path.read_bytes()
        environment = {**self.environment, "CONF_DIR": str(path.parent), "MODELS_CONFIG_PUBLISH": "0"}
        producer_id = staff.StaffId("i1716-registry-5-producer")
        showrunner_id = staff.StaffId("i1716-registry-5-showrunner")
        worker_id = staff.StaffId("i1716-registry-5-worker")
        record = staff.StaffSnapshot((
            staff.StaffRow(producer_id, "producer", "i1716-live-producer", staff.StaffRoot(),
                           current_session=producer_id),
            staff.StaffRow(showrunner_id, "showrunner", "fixture-i1716-showrunner", staff.StaffRoot(),
                           current_session=showrunner_id),
            staff.StaffRow(worker_id, "worker", "fixture-i1716-worker", staff.ReportsTo(showrunner_id),
                           current_session=worker_id, role=staff.KnownWorkerRole("impl")),
        ))
        for key, role in (("unit.fixture-i1716-unit.model", "unit"),
                          ("unit.i1716-test-parent/fixture-i1716-unit.model", "unit"),
                          ("producer.i1716-live-producer.model", "producer"),
                          ("showrunner.fixture-i1716-showrunner.model", "showrunner"),
                          (f"worker.{worker_id}.model", "worker")):
            with self.subTest(key=key), patch.object(staff, "initial_snapshot", return_value=record):
                result = invoke_cli(models_registry, models_registry.main,
                                    ["role-store", "--task", key, "--value", "codex:gpt-test:high"],
                                    environment, self.repo)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"named {role} profiles require a test role", result.stderr)
                self.assertEqual(path.read_bytes(), before)

    def test_role_store_accepts_a_test_unit_without_a_reserved_name(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {"roles": {"unit.model": "claude:opus:high"}})
        self.seed()
        environment = {**self.environment, "CONF_DIR": str(path.parent), "MODELS_CONFIG_PUBLISH": "0"}
        parent = staff.StaffRow(staff.StaffId("parent"), "test_showrunner", "test-parent", staff.StaffRoot(),
                                current_session=staff.StaffId("parent"))
        row = staff.StaffRow(staff.StaffId("unit"), "test_unit", "test-unit", staff.ReportsTo(parent.id),
                             current_session=staff.StaffId("unit"), unit_type=staff.UnitDetails("direct"))
        key = f"unit.{parent.name}/{row.name}.model"
        with staff.supplied_snapshot(staff.StaffSnapshot((parent, row))):
            result = invoke_cli(models_registry, models_registry.main,
                                ["role-store", "--task", key, "--value", "codex:gpt-test:high"],
                                environment, self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        owner = models_registry.resolve_profile_owner("unit", row.id, staff.StaffSnapshot((parent, row)))
        rows = registry_rows.role_values(path.read_text())
        self.assertEqual(rows[("roles", owner.key)], "codex:gpt-test:high")
        self.assertNotIn(("roles", key), rows)

    def test_role_store_saves_profiles_with_local_or_deferred_publication(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {"roles": {"designer.model": "codex:gpt-test:medium"}})
        self.seed()
        initial_tip = self.git("rev-parse", "origin/main").stdout
        for publish, key, value in (
            ("0", "designer.model", "codex:gpt-test:high"),
            ("later", "designer.model", "codex:gpt-test:medium"),
            ("0", "designer.i1716-registry-11-layout.model", "codex:gpt-test:high"),
        ):
            with self.subTest(publish=publish, key=key), patch.object(models_registry, "DEFAULT_PATH", path):
                if key != "designer.model":
                    _ = write_registry(path, {})
                environment = {**self.environment, "CONF_DIR": str(path.parent),
                               "XDG_STATE_HOME": str(self.root / "state"),
                               "MODELS_CONFIG_PUBLISH": publish, "MODELS_CONFIG_TIER_ONLY": "1"}
                result = invoke_cli(models_registry, models_registry.main,
                                    ["role-store", "--task", key, "--value", value], environment, self.repo)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(models_registry.parse_registry(path.read_text())["roles"], {key: value})
                self.assertEqual(self.git("rev-parse", "origin/main").stdout, initial_tip)

    def test_profile_edit_preserves_a_changed_remote_fallback(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {
            "roles": {"designer.model": "codex:gpt-test:high"},
        })
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        owner = models_registry.resolve_profile_owner("designer", "i1716-registry-1-layout", staff.StaffSnapshot(()))
        replacement = models_registry.role_profile("claude", "opus", "high")
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path):
            snapshot = models_registry.preview_snapshot()
            edit = models_registry.prepare_profile_edit("designer", owner, "", snapshot, replacement)
            with main_push_lock.merge_lock(self.repo, "registry-test"):
                deferred = models_registry.apply_profile_edit(edit, owner)
                self.assertEqual(deferred.publication, models_registry.RegistryPublication.UNCONFIRMED)
                self.assertEqual(path.read_text(), snapshot.text)
                self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), original)
            _ = write_registry(path, {"roles": {"designer.model": "codex:gpt-test:medium"}}, update=True)
            _ = self.git("commit", "-qam", "change the designer default")
            _ = self.git("push", "-q", "origin", "main")
            _ = self.git("reset", "--hard", original)
            with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
                _ = models_registry.apply_profile_edit(edit, owner)
            self.assertNotIn(owner.key + "=", path.read_text())
            current = models_registry.preview_snapshot()
            edit = models_registry.prepare_profile_edit("designer", owner, "", current, replacement)
            saved = models_registry.apply_profile_edit(edit, owner)
            self.assertEqual(saved.publication, models_registry.RegistryPublication.SHARED)
            remote = self.git("show", "origin/main:config/models.conf").stdout
            roles = models_registry.parse_registry(remote)["roles"]
            self.assertEqual(roles[owner.key], replacement.value())
            self.assertEqual(roles["designer.model"], "codex:gpt-test:medium")

    def test_same_profile_edit_confirms_a_push_after_local_reconciliation_fails(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {"roles": {"designer.model": "codex:gpt-test:high"}})
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        merge_head = self.repo / ".git/MERGE_HEAD"
        hook = self.write(self.repo / land_main.HOOK_PATH, f'printf "%s\\n" "{original}" > .git/MERGE_HEAD\n')
        owner = models_registry.resolve_profile_owner("designer", "i1716-registry-1-layout", staff.StaffSnapshot(()))
        replacement = models_registry.role_profile("claude", "opus", "high")
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path):
            snapshot = models_registry.preview_snapshot()
            edit = models_registry.prepare_profile_edit("designer", owner, "", snapshot, replacement)
            first = models_registry.apply_profile_edit(edit, owner)
            self.assertEqual(first.publication, models_registry.RegistryPublication.UNCONFIRMED)
            self.assertIn("local reconciliation failed", first.detail)
            self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), original)
            remote = self.git("--git-dir", str(self.remote), "rev-parse", "main").stdout.strip()
            remote_text = self.git("show", f"{remote}:config/models.conf").stdout
            self.assertEqual(models_registry.parse_registry(remote_text)["roles"][owner.key], replacement.value())
            merge_head.unlink()
            hook.unlink()
            retry = models_registry.apply_profile_edit(edit, owner)
            self.assertEqual(retry.publication, models_registry.RegistryPublication.SHARED)
            self.assertEqual(retry.text, remote_text)
            self.assertEqual(self.git("rev-parse", "HEAD", "origin/main").stdout.splitlines(), [remote, remote])
            _ = write_registry(path, {"roles": {owner.key: "claude:sonnet:high"}}, update=True)
            _ = self.git("commit", "-qam", "change the published designer profile")
            _ = self.git("push", "-q", "origin", "main")
            with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
                _ = models_registry.apply_profile_edit(edit, owner)

    def test_preview_uses_the_published_pair_during_a_partial_move(self) -> None:
        model_file = write_registry(self.repo / "config/models.conf", {"assignments": {"cli": "codex"}})
        cli = self.write(model_file.with_name("cli.conf"), "merge_branch.codex.model=gpt-test:medium\n")
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        trace = self.write(self.root / "launch-git-trace", "")
        probe = RegistryReadProbe(self.root, cli)
        result = subprocess.run(
            [sys.executable, "-c", "from scripts.lib.models_registry import launch_snapshot; launch_snapshot()"],
            env=probe.environment({**self.environment, "CONF_DIR": str(model_file.parent), "GIT_TRACE": str(trace)}),
            text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(trace.read_text(), "")
        self.assertEqual(len(probe.reads()), 1)
        _ = write_registry(model_file, {"assignments": ExactRows({})}, update=True)
        _ = self.write(cli, "family=claude\nmerge_branch.claude.model=opus:high\n")
        _ = self.git("commit", "-qam", "move CLI family settings")
        migrated = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", original)
        _ = self.git("checkout", migrated, "--", "config/cli.conf")
        marker = waiting_rows.move_marker(self.repo)
        _ = self.write(marker, json.dumps({"source": original, "target": migrated}))
        environment = {**self.environment, "CONF_DIR": str(model_file.parent)}
        with patch.dict(os.environ, environment, clear=True):
            captured = models_registry.preview_snapshot()
            launch = models_registry.LaunchModelConfiguration(*captured)
            settings = models_registry.launch_settings("cli", "merge_branch", configuration=launch)
            self.assertEqual(settings, models_registry.LaunchSettings("codex", "gpt-test", "medium", ""))
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), original)
        self.assertEqual(cli.read_text(), "family=claude\nmerge_branch.claude.model=opus:high\n")

    def _save_during_registry_move(self, *values: str) -> tuple[str, list[str]]:
        registry = self.write(self.repo / "config/models.conf", "[fixture]\nmodel=old\n")
        colors = self.write(self.repo / "config/statusline.conf", "account.claude1=brown\n")
        self.seed()
        base = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.write(colors, "account.claude1=#445566\n")
        _ = self.git("commit", "-qam", "incoming color")
        _ = self.git("push", "-q", "origin", "main")
        _ = self.git("reset", "--hard", base)
        _ = self.write(colors, "account.claude1=#112233\n")

        environment = {**self.environment, "CONF_DIR": str(colors.parent),
                       "XDG_STATE_HOME": str(self.root / "state"), "MODELS_CONFIG_PUBLISH": "1",
                       "TMPDIR": str(self.root)}
        caller = get_ident()
        attempted, blocked = Event(), Event()
        flock, give = fcntl.flock, waiting_rows.give
        saves: list[Future[list[int]]] = []

        def observe_lock(descriptor: TextIO, operation: int) -> None:
            if get_ident() != caller and operation == fcntl.LOCK_EX:
                try:
                    flock(descriptor, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    blocked.set()
                else:
                    attempted.set()
                    return
                attempted.set()
            flock(descriptor, operation)

        def save() -> list[int]:
            return [live_settings.main(["statusline", "account.claude1", value]) for value in values]

        with patch.dict(os.environ, environment, clear=True), \
                patch.object(models_registry, "DEFAULT_PATH", registry), \
                patch.object(fcntl, "flock", observe_lock), ThreadPoolExecutor(max_workers=1) as executor:
            def start_save(checkout: Path, rows: waiting_rows.WaitingRows,
                           environment: dict[str, str] | None = None) -> None:
                if environment is None:
                    saves.append(executor.submit(save))
                    self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS))
                    self.assertTrue(blocked.is_set(), "The Save acquired the lock during the move")
                give(checkout, rows, environment)

            before = registry.read_text()
            with patch.object(waiting_rows, "give", start_save):
                _ = models_registry.store_registry(registry, before, before, "fixture")
            self.assertEqual(len(saves), 1)
            self.assertEqual(saves[0].result(timeout=TEST_HANG_GUARD_SECS), [0] * len(values))
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                queued = [row.value for row in journal.changes]
                queued.extend(save.value for keys in journal.accepted.values() for save in keys.values()
                              if isinstance(save, waiting_rows.AcceptedSave))
                return colors.read_text(), queued

    def test_registry_pull_and_save_share_one_lock_until_restore(self) -> None:
        text, pending = self._save_during_registry_move("#667788", "#112233")
        self.assertEqual(text, "account.claude1=#112233\n")
        self.assertEqual(pending, ["#112233"])

    def test_a_save_matching_the_registry_pull_leaves_no_receipt(self) -> None:
        text, pending = self._save_during_registry_move("#445566")
        self.assertEqual(text, "account.claude1=#445566\n")
        self.assertEqual(pending, [])

    def test_registry_publication_finishes_a_failed_write_at_the_same_tip(self) -> None:
        before = "[fixture]\nmodel=old\nsecond=old\n"
        registry = self.write(self.repo / "config/models.conf", before)
        self.seed()
        _ = self.write(registry, before.replace("second=old", "second=new"))
        _ = self.git("commit", "-qam", "incoming registry")
        target = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("push", "-q", "origin", "main")
        _ = self.git("reset", "--hard", "HEAD^")
        local = before.replace("model=old", "model=local")
        _ = self.write(registry, local)
        def fail_registry(file: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if file == registry:
                raise OSError("fixture registry write failed")
            write_text_atomic(file, text, new_file_mode=new_file_mode)

        environment = {**self.environment, "MODELS_CONFIG_PUBLISH": "1",
                       "XDG_STATE_HOME": str(self.root / "state"), "TMPDIR": str(self.root)}
        expected = local.replace("second=old", "second=new")
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", registry):
            with patch.object(waiting_rows, "write_text_atomic", fail_registry):
                with self.assertRaisesRegex(OSError, "fixture registry write failed"):
                    _ = models_registry.store_registry(registry, local, local, "fixture")
            self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), target)
            self.assertEqual(registry.read_text(), local)
            self.assertIn(json.dumps(expected), waiting_rows.move_marker(self.repo).read_text())
            self.assertTrue(models_registry.publish_pending(registry))
        self.assertEqual(self.git("rev-parse", "HEAD^").stdout.strip(), target)
        self.assertEqual(registry.read_text(), expected)
        self.assertEqual(self.git("show", "origin/main:config/models.conf").stdout, expected)
        self.assertFalse(waiting_rows.move_marker(self.repo).exists())

    def _publish_catalog_with_pending_family(self, *, peer_advances: bool) -> None:
        before = "[codex.families]\ncustom=gpt-6.2-sol\n[codex.agents]\ngpt-6.2-sol=low\n"
        registry = self.write(self.repo / "config/models.conf", before)
        self.seed()
        first_family = "gpt-6.1-sol" if peer_advances else "gpt-6.3-sol"
        incoming = before.replace("custom=gpt-6.2-sol", f"custom={first_family}")
        _ = self.write(registry, incoming)
        _ = self.git("commit", "-qam", "incoming family")
        _ = self.git("push", "-q", "origin", "main")
        peer_tip = ""
        if peer_advances:
            _ = self.write(registry, incoming.replace("custom=gpt-6.1-sol", "custom=gpt-6.3-sol"))
            _ = self.git("commit", "-qam", "newer peer family")
            peer_tip = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", "origin/main^")
        local = before.replace("custom=gpt-6.2-sol", "custom=gpt-6.1-sol")
        _ = self.write(registry, local)
        catalog = local + "gpt-6.3-sol=high\n"
        environment = {**self.environment, "MODELS_CONFIG_PUBLISH": "1",
                       "XDG_STATE_HOME": str(self.root / "state"), "TMPDIR": str(self.root)}
        land = land_main.land
        attempts: list[str] = []

        def advance_peer(repo: Path, commit: str, branch: str) -> land_main.Landed:
            attempts.append(self.git("show", f"{commit}:config/models.conf").stdout)
            if peer_tip and len(attempts) == 1:
                _ = self.git("push", "-q", "origin", f"{peer_tip}:main")
            return land(repo, commit, branch)

        spaced = catalog.replace("\n[codex.agents]", "\n\n[codex.agents]")
        expected = spaced.replace("custom=gpt-6.1-sol", "custom=gpt-6.3-sol") if peer_advances else spaced
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", registry), \
                patch.object(land_main, "land", advance_peer):
            self.assertEqual(models_registry.store_registry(registry, local, catalog, "fixture", additive_catalog=True),
                             expected)
        self.assertEqual(self.git("show", "origin/main:config/models.conf").stdout, expected)
        self.assertEqual(attempts, [spaced, expected] if peer_advances else [spaced])

    def test_catalog_publication_keeps_an_earlier_pending_family_downgrade(self) -> None:
        self._publish_catalog_with_pending_family(peer_advances=False)

    def test_catalog_retry_keeps_the_newer_peer_family_after_the_downgrade_is_shared(self) -> None:
        self._publish_catalog_with_pending_family(peer_advances=True)

    def test_a_deferred_registry_write_waits_for_move_restore(self) -> None:
        before = "[fixture]\nmodel=old\nsecond=old\n"
        registry = self.write(self.repo / "config/models.conf", before)
        self.seed()
        base = self.git("rev-parse", "HEAD").stdout.strip()
        incoming = before.replace("second=old", "second=new")
        _ = self.write(registry, incoming)
        _ = self.git("commit", "-qam", "incoming registry")
        target = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", base)
        local = before.replace("model=old", "model=local")
        _ = self.write(registry, local)
        after = local.replace("model=local", "model=latest")
        environment = {**self.environment, "MODELS_CONFIG_PUBLISH": "later",
                       "XDG_STATE_HOME": str(self.root / "state"), "TMPDIR": str(self.root)}
        attempted = Event()
        blocked: list[bool] = []
        flock = fcntl.flock

        def observe_lock(lock: TextIO, operation: int) -> None:
            if Path(lock.name).name == "waiting.lock" and get_ident() != caller:
                try:
                    flock(lock, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    blocked.append(True)
                else:
                    blocked.append(False)
                attempted.set()
            flock(lock, operation)

        caller = get_ident()
        with patch.dict(os.environ, environment, clear=True), patch.object(fcntl, "flock", observe_lock), \
                ThreadPoolExecutor(max_workers=1) as executor:
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                move = waiting_rows.move_target(self.repo, target, journal, fast_forward=True)
                rows = waiting_rows.check_move(self.repo, move, journal)
                writer = executor.submit(models_registry.store_registry, registry, local, after, "deferred fixture")
                self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(blocked, [True])
                self.assertEqual(registry.read_text(), local)
                waiting_rows.apply_move(self.repo, rows, journal)
            expected = after.replace("second=old", "second=new")
            self.assertEqual(writer.result(timeout=TEST_HANG_GUARD_SECS), expected)
        self.assertEqual(registry.read_text(), expected)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), target)

    def test_registry_publication_runs_the_hook_with_the_landed_commit_under_the_lock(self) -> None:
        self.seed()
        path = self.write(self.repo / "config/models.conf", "[fixture]\nmodel=old\n")
        _ = self.git("add", "config/models.conf")
        _ = self.git("commit", "-m", "seed registry")
        _ = self.git("push", "origin", "main")
        log = self.root / "hook-log"
        _ = self.write(self.repo / ".claude/config/post_push.sh",
                       f'printf "%s\\n" "$LANDED_SHA" > "{log}"\n')
        _ = self.write(self.remote / "hooks/pre-receive",
                       f'#!/bin/sh\nif flock -n "{self.repo}/.git/main-push.lock" true; then exit 93; fi\n'
                       + 'flock -n "$XDG_STATE_HOME/live-settings/waiting.lock" true\n')
        (self.remote / "hooks/pre-receive").chmod(0o755)
        tools = self.root / "lease-git"
        tools.mkdir()
        lease_log = self.root / "index-leases"
        binary = shutil.which("git")
        assert binary is not None
        lease_check = self.root / "lease-check"
        # A shell stand-in sends only the Git calls with a leased index to the Python check.
        _ = self.write(tools / "git", f"""#!/bin/sh
index=${{GIT_INDEX_FILE-}}
folder=${{index%/*}}
case $index in */*) name=${{folder##*/}} ;; *) name= ;; esac
case $name in models-index*|models-ff-index*) exec {shlex.quote(str(lease_check))} "$@" ;; esac
exec {shlex.quote(binary)} "$@"
""")
        (tools / "git").chmod(0o755)
        write_python_tool(lease_check, """import fcntl, os, sys
from pathlib import Path
from scripts.lib import build_folders
index = os.environ.get("GIT_INDEX_FILE", "")
if index:
    folder = Path(index).parent
    if folder.name.startswith(("models-index", "models-ff-index")):
        lock = folder.with_name(folder.name + ".lock").stat()
        inherited = []
        for entry in Path("/dev/fd").iterdir():
            try:
                if os.path.samestat(os.fstat(int(entry.name)), lock):
                    inherited.append(int(entry.name))
            except OSError:
                pass
        assert inherited, "The Git child has no folder lease"
        fcntl.flock(inherited[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
        with open(""" + repr(str(lease_log)) + """, "a") as output:
            output.write(folder.name + " " + build_folders.build_folder_state(folder) + "\\n")
os.execv(""" + repr(binary) + """, [""" + repr(binary) + """, *sys.argv[1:]])
""")
        before = path.read_text()
        environment = {**self.environment, "MODELS_CONFIG_PUBLISH": "1",
                       "XDG_STATE_HOME": str(self.root / "state"),
                       "TMPDIR": str(self.root), "PATH": str(tools) + os.pathsep + self.environment.get("PATH", os.defpath)}
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(models_registry, "DEFAULT_PATH", path):
            result = models_registry.store_registry(path, before, before.replace("old", "new"), "fixture")
        landed = self.git("rev-parse", "origin/main").stdout.strip()
        self.assertEqual(result, "[fixture]\nmodel=new\n")
        self.assertEqual(log.read_text(), landed + "\n")
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), landed)
        for tool in ("models-index", "models-ff-index"):
            with self.subTest(child=tool):
                self.assertIn(tool + " held", lease_log.read_text().splitlines())
        self.assertTrue((self.repo / ".git" / main_push_lock.RECORD_NAME).is_file())


class CatalogSyncTests(unittest.TestCase):
    def test_sync_codex_catalog(self) -> None:
        script = Path(__file__).resolve().parents[1] / "agents/test_sync_codex_catalog.sh"
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class RegistryRowReplayTests(unittest.TestCase):
    def test_dec8_form_converts_to_approved_roles(self) -> None:
        fixtures = Path(__file__).with_name("fixtures") / "role_migration"
        models = (fixtures / "dec8" / "models.conf.fixture").read_text(encoding="utf-8")
        cli = (fixtures / "legacy" / "cli.conf.fixture").read_text(encoding="utf-8")
        before = models_registry.ConfigurationPair(models, "# one of: claude, codex\nfamily=codex\n\n" + cli)
        after = models_registry._role_migration_candidate(before)  # pyright: ignore[reportPrivateUsage]
        sections = registry_rows.parse_registry(after.models)
        self.assertEqual(sections["roles"], {
            "producer": "claude:fable:medium", "showrunner": "claude:opus:high", "unit": "claude:opus:medium",
            "unit.east/duplicate": "claude:opus:high", "worker": "codex:sol:high, claude:opus:high",
            "worker.review": "codex:sol:high, claude:opus:xhigh", "worker.test-staff": "claude:opus:medium",
            "designer": "codex:astra:xhigh", "design_reviewer": "codex:astra:xhigh",
        })
        self.assertEqual(sections["compact_windows"], {"producer": "383000", "showrunner": "283800", "unit": "283800"})
        self.assertEqual(sections["service_tiers"], {"worker": "flex", "worker.test": "fast"})
        self.assertNotIn("direct.claude", sections)
        self.assertIn("interactive.family=codex", after.cli)
        self.assertEqual(models_registry._role_migration_candidate(after), after)  # pyright: ignore[reportPrivateUsage]
        published = models_registry._migration_publication_edits(after)  # pyright: ignore[reportPrivateUsage]
        published_roles = registry_rows.parse_registry(published.models)["roles"]
        self.assertEqual(published_roles["producer"], "claude:fable:medium, codex:astra:medium")
        self.assertEqual(published_roles["showrunner"], "claude:opus:high, codex:sol:high")
        self.assertEqual(published_roles["worker.review"], "codex:sol:high, claude:opus:")
        for unit_line in ("", "unit =claude:opus:medium\n", "unit=claude:opus:medium # note\n"):
            with self.subTest(unit_line=unit_line):
                changed = after._replace(models=after.models.replace("unit=claude:opus:medium\n", unit_line, 1))
                with self.assertRaisesRegex(ValueError, r"\[roles\] unit line"):
                    _ = models_registry._migration_publication_edits(changed)  # pyright: ignore[reportPrivateUsage]

    def test_role_row_requires_a_value_separator(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing value separator for role key 'unit'"):
            _ = registry_rows.configuration_rows("[roles]\nunit # example=claude:opus:high\n")

    def test_replay_places_new_rows_and_edits_existing_rows_in_place(self) -> None:
        edit = registry_rows.RowChange("producers", "bob", "bob=claude:fable:high")
        director = registry_rows.RowChange("production.codex", "director", "director=sol:high")
        for case, change, keys, tail, added_space in (
            ("before another section", edit, "morty=claude:fable:high\ndwight=claude:fable:high\n",
             "\n# Directors\n[production.claude]\n", ""),
            ("without keys", edit, "# Producers\n", "\n[production.claude]\n", ""),
            ("at the end", edit, "dwight=claude:fable:high\n", "\n# End of registry\n", ""),
            ("empty production section below its comment", director,
             "# Set-model stores the Codex defaults for director and showrunner here.\n", "", ""),
            ("empty producers before another section", edit, "", "[assignments]\nproduction=claude\n", "\n"),
        ):
            with self.subTest(case=case):
                prefix = f"[{change.section}]\n{keys}"
                self.assertEqual(registry_rows.replay(prefix + tail, [change], False),
                                 f"{prefix}{change.replacement}\n{added_space}{tail}")

        prefix = "[producers]\nmorty=claude:fable:high\n\n[assignments]\nproduction=claude\n\n[producers]\n"
        last_key = "dwight=claude:fable:high\n"
        suffix = "\n# Directors\n[production.claude]\n"
        for case, change, expected in (
            ("new row in a repeated section", edit, f"{last_key}{edit.replacement}\n"),
            ("replace a key in the second block",
             registry_rows.RowChange("producers", "dwight", "dwight=claude:opus:high"), "dwight=claude:opus:high\n"),
            ("delete a key in the second block", registry_rows.RowChange("producers", "dwight", ""), ""),
        ):
            with self.subTest(case=case):
                self.assertEqual(registry_rows.replay(prefix + last_key + suffix, [change], False),
                                 prefix + expected + suffix)


class LaunchSettingsTests(unittest.TestCase):
    root: Path = Path()
    path: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "models.conf"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "CLAUDE_CONFIG_DIR": str(self.root / "claude-config"),
            "CONF_DIR": str(self.path.parent),
            "MODELS_CONFIG_PUBLISH": "0",
            "MODELS_CONFIG_TIER_ONLY": "1",
            "CODEX_PACER_TIER_FILE": str(self.root / "absent-tier"),
        })))

    def shell_settings(self, section: str, key: str) -> tuple[str, ...]:
        result = subprocess.run([
            "bash", "-c", 'source "$1"; agents_resolve "$2.$3" || exit; ' +
            'printf "%s\\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT" "$AGENT_SERVICE_TIER"',
            "settings-test", str(Path(__file__).resolve().parents[1] / "agents/models_config.sh"), section, key,
        ], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        return tuple(result.stdout.splitlines())

    @staticmethod
    def settings(section: str, key: str) -> models_registry.LaunchSettings:
        if (section, key) == models_registry.PRODUCER_PROFILE_ROW:
            return models_registry.producer_launch_settings()
        return models_registry.launch_settings(section, key)

    def test_legacy_producer_profile_and_fence_use_the_stored_kind(self) -> None:
        live_id, test_id = staff.StaffId("live"), staff.StaffId("test")
        live = staff.StaffRow(live_id, "producer", "i1716-live-producer", staff.StaffRoot(), current_session=live_id)
        test = staff.StaffRow(test_id, "test_producer", "test-producer", staff.StaffRoot(), current_session=test_id)
        _ = write_registry(self.path, {"producer_defaults": {"model": "claude:opus:high"},
            "roles": {f"producer.{row.name}.model": "claude:sonnet:high" for row in (live, test)},
            "claude.agents": {"opus": "high", "sonnet": "high"}})
        with (staff.supplied_snapshot(staff.StaffSnapshot((live, test))),
              patch.object(staff, "pending_profile_owner", return_value=()) as pending):
            configuration = models_registry.launch_snapshot()
            self.assertFalse(models_registry.producer_profile_is_bound(live.name, configuration))
            self.assertTrue(models_registry.producer_profile_is_bound(test.name, configuration))
            self.assertEqual(models_registry.producer_launch_settings(name=live.name, configuration=configuration).model, "opus")
            pending.assert_not_called()
            self.assertEqual(models_registry.producer_launch_settings(name=test.name, configuration=configuration).model, "sonnet")
            pending.assert_called_once_with((f"producer.{test.name}.model",), staff.StaffId(""), "",
                                            operation="", test_destination_only=False)

    def test_missing_message_reviewer_keeps_the_legacy_lookup_result(self) -> None:
        _ = self.path.write_text("[roles]\nunit=claude:opus:high\nmessage_review.reviewer=claude:opus:medium\n" +
                                 "\n[claude.agents]\nopus=medium,high\n")
        self.assertEqual(self.settings("message_review", "reviewer"), ("claude", "opus", "medium", ""))
        legacy = "[assignments]\nproduction=claude\n\n[production.claude]\ndirector=opus:high\n"
        for form in ("[roles]\nunit=claude:opus:high\n", legacy,
                     legacy + "\n[message_review.claude]\nreviewer=opus:high\n"):
            with self.subTest(form=form):
                _ = self.path.write_text(form + "\n[claude.agents]\nopus=medium,high\n")
                self.assertEqual(self.settings("production", "director"), ("claude", "opus", "high", ""))
                with self.assertRaisesRegex(ValueError, r"no \[assignments\] entry for 'message_review'"):
                    _ = self.settings("message_review", "reviewer")

    def test_legacy_message_reviewer_matches_main(self) -> None:
        fallback = ("opus", "medium")
        sonnet = ("sonnet", "high")
        claude_assignment = "message_review=claude\n"
        codex_assignment = "message_review=codex\n"
        claude_pair = "sonnet:high"
        codex_pair = "gpt-test:high"
        cases = (
            ("unassigned", "", claude_pair, codex_pair, fallback),
            ("missing row", claude_assignment, "", "", fallback),
            ("Claude assignment", claude_assignment, claude_pair, codex_pair, sonnet),
            ("task assignment", "message_review.reviewer=claude\n", claude_pair, codex_pair, sonnet),
            ("Claude task override", codex_assignment + "message_review.reviewer=claude\n", claude_pair, codex_pair, sonnet),
            ("Codex assignment without a Codex row", codex_assignment, claude_pair, "", fallback),
            ("Codex assignment with an invalid Codex row", codex_assignment, claude_pair, "gpt-test:low", fallback),
            ("Codex assignment with a valid Codex row", codex_assignment, claude_pair, codex_pair, ("gpt-test", "high")),
            ("native effort", claude_assignment, "sonnet", "", fallback),
            ("invalid effort", claude_assignment, "sonnet:low", "", fallback),
            ("alternate only", claude_assignment, "", codex_pair, fallback),
        )

        def run(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(argv, timeout=timeout, env=env, capture_output=True, text=True)

        environment = {**os.environ, "MODELS_CONFIG_FILE": str(self.path)}
        for name, assignments, claude, codex, expected in cases:
            with self.subTest(case=name):
                sections = [f"[assignments]\nproduction=claude\n{assignments}"]
                if claude:
                    sections.append(f"[message_review.claude]\nreviewer={claude}\n")
                if codex:
                    sections.append(f"[message_review.codex]\nreviewer={codex}\n")
                sections.extend(("[claude.agents]\nsonnet=high\n", "[codex.agents]\ngpt-test=high\n"))
                _ = self.path.write_text("\n".join(sections))
                self.assertEqual(review.reviewer_assignment(run, environment, TEST_HANG_GUARD_SECS), expected)

    def test_message_reviewer_role_accepts_a_service_tier(self) -> None:
        rows = registry_rows.role_values("[roles]\nmessage_review.reviewer=claude:opus:medium\n"
                                        + "[service_tiers]\nmessage_review.reviewer=flex\n")
        self.assertEqual(rows["roles", "message_review.reviewer.service_tier"], "flex")

    def forced_worker_shell_settings(self) -> tuple[str, ...]:
        result = subprocess.run([
            "bash", "-c", 'source "$1"; _agents_resolve_task direct.test codex worker.staff-one.model worker.test.model ' +
            '&& printf "%s\\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT" "$AGENT_SERVICE_TIER"',
            "settings-test", str(Path(__file__).resolve().parents[1] / "agents/models_config.sh"),
        ], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        return tuple(result.stdout.splitlines())

    def test_named_tier_applies_when_a_forced_family_uses_the_worker_kind_model(self) -> None:
        _ = write_registry(self.path, {"roles": {
            "worker": "claude:opus:high", "worker.test": "codex:gpt-test:high",
            "worker.staff-one": "claude:opus:low",
        }, "service_tiers": {"worker.staff-one": "fast", "worker.test": "flex"},
            "codex.agents": {"gpt-test": "high"}}, base_text="[test_fixture]\n")
        launch = models_registry.resolve_profile("worker", "", "", "staff-one", "test",
            models_registry.launch_snapshot(), requested_family="codex")
        self.assertEqual((launch.settings.model, launch.settings.service_tier), ("gpt-test", "fast"))
        self.assertEqual(self.forced_worker_shell_settings(), launch.settings)

    def test_legacy_forced_worker_family_uses_the_kind_tier(self) -> None:
        _ = write_registry(self.path, {
            "assignments": {"direct": "claude"},
            "roles": {"worker.staff-one.model": "claude:opus:low"},
            "role_service_tiers": {"worker.staff-one": "fast", "worker.test": "flex"},
            "direct.codex": {"test": "gpt-test:high"}, "codex.agents": {"gpt-test": "high"},
        }, base_text="[test_fixture]\n")
        self.assertEqual(self.forced_worker_shell_settings(), ("codex", "gpt-test", "high", "flex"))

    def test_forced_worker_family_can_use_the_shared_model_after_two_other_family_rows(self) -> None:
        _ = write_registry(self.path, {"roles": {
            "worker": "codex:gpt-test:high", "worker.test": "claude:opus:medium",
            "worker.staff-one": "claude:opus:low",
        }, "service_tiers": {"worker.staff-one": "fast", "worker.test": "flex"},
            "claude.agents": {"opus": "low,medium"}, "codex.agents": {"gpt-test": "high"}},
            base_text="[test_fixture]\n")
        snapshot = models_registry.launch_snapshot()
        launch = models_registry.resolve_profile("worker", "", "", "staff-one", "test",
            snapshot, requested_family="codex")
        self.assertEqual((launch.key, launch.settings), ("worker.model", ("codex", "gpt-test", "high", "fast")))
        self.assertEqual(self.forced_worker_shell_settings(), launch.settings)
        self.assertEqual(models_registry.launch_settings("direct", "test", family="codex", configuration=snapshot),
                         ("codex", "gpt-test", "high", "flex"))

    def test_catalog_save_adds_window_comments_only_in_the_window_section(self) -> None:
        before = ("[roles]\nproducer=claude:opus:high\nproducer.compact_window=claude:opus:low\n\n"
                  "[compact_windows]\nproducer=300000\n")
        _ = self.path.write_text(before)
        saved = models_registry.save_registry(self.path, before, before + "\n[codex.agents]\ngpt-test=high\n",
                                              "fixture catalog", additive_catalog=True)
        self.assertEqual(saved.text, before.replace("[compact_windows]\n",
                         "[compact_windows]\n# text: auto or a token count\n") + "\n[codex.agents]\ngpt-test=high\n")

    def test_resume_uses_the_bare_unit_window_when_a_namesake_is_retired(self) -> None:
        from scripts.agents import member_launch, pane_record

        record = self.namesake_units("duplicate")
        member, namesake = record.rows[2:]
        retired = replace(namesake, worktree=staff.RemovedWorktree("natedev", self.root))
        record = staff.StaffSnapshot((*record.rows[:3], retired))
        _ = write_registry(self.path, {"roles": {"unit": "claude:opus:high", "unit.duplicate": "claude:sonnet:high"},
            "compact_windows": {"unit": "280000", "unit.duplicate": "320000"},
            "claude.agents": {"opus": "high", "sonnet": "high"}}, base_text="[test_fixture]\n")
        configuration = models_registry.launch_snapshot()
        self.assertEqual(member_launch.staff_launch_settings(member, record, configuration).model, "sonnet")
        self.assertEqual(pane_record.member_compact_window(member.current_session, record, configuration=configuration),
                         ["--autocompact", "320000"])

    def test_approved_window_uses_the_qualified_address_and_accepts_design_roles(self) -> None:
        _ = write_registry(self.path, {"roles": {"unit": "claude:opus:high"},
            "compact_windows": {"unit": "280000", "unit.east/duplicate": "310000",
                                "designer": "320000", "design_reviewer": "330000"}}, base_text="[test_fixture]\n")
        configuration = models_registry.launch_snapshot()
        owner = models_registry.ProspectiveUnitOwner("unit.duplicate.model", "duplicate", "east",
                                                      "", True, "", (), ())
        self.assertEqual(models_registry.compact_window_arguments("unit", configuration=configuration,
                         profile_owner=owner), ["--autocompact", "310000"])
        windows: dict[registry_rows.RoleKind, str] = {"designer": "320000", "reviewer": "330000"}
        for role, value in windows.items():
            with self.subTest(role=role):
                self.assertEqual(models_registry.compact_window_arguments(role, configuration=configuration),
                                 ["--autocompact", value])

    def test_legacy_named_window_reports_an_unknown_key_and_blocks_a_write(self) -> None:
        text = "[assignments]\ndirect=claude\n\n[compact_windows]\nunit.named=320000\n"
        _ = self.path.write_text(text)
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(models_registry.compact_window_arguments("unit", instance="named"), [])
        self.assertIn("compact_windows.unit.named: no role has this name", errors.getvalue())
        with self.assertRaisesRegex(ValueError, "invalid role 'unit.named'"):
            _ = models_registry.save_compact_window("unit", 310000)
        self.assertEqual(self.path.read_text(), text)

    def test_legacy_window_write_reports_the_invalid_role_before_parsing_its_name(self) -> None:
        text = "[assignments]\ndirect=claude\n\n[compact_windows]\nunit.%ZZ=320000\n"
        _ = self.path.write_text(text)
        with self.assertRaisesRegex(ValueError, r"^\[compact_windows\] has an invalid role 'unit\.%ZZ'\.$"):
            _ = models_registry.save_compact_window("unit", 310000)
        self.assertEqual(self.path.read_text(), text)

    def test_approved_window_write_keeps_the_model_for_the_producer_named_compact_window(self) -> None:
        model = "producer.compact_window=claude:opus:low\n"
        _ = self.path.write_text(f"[roles]\nproducer=claude:opus:high\n{model}\n[compact_windows]\nproducer=300000\n")
        saved = models_registry.save_compact_window("producer", 310000)
        self.assertIn(model, saved.text)
        self.assertEqual(models_registry.checked_compact_windows(saved.text), {"producer": "310000"})

    def test_launch_snapshot_rejects_dec8_addresses(self) -> None:
        for text in ("[roles]\nworker.test.model=claude:opus:high\n",
                     "[role_service_tiers]\nworker.test=fast\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "require migration"):
                _ = self.path.write_text(text)
                _ = models_registry.launch_snapshot()

    def test_invalid_unrelated_profile_does_not_block_a_worker(self) -> None:
        _ = write_registry(self.path, {"roles": {"worker": "claude:opus:high", "designer": "invalid"},
            "claude.agents": {"opus": "high"}}, base_text="[test_fixture]\n")
        self.assertEqual(self.settings("direct", "test").model, "opus")
        with patch.object(models_registry, "parse_role_profiles", wraps=models_registry.parse_role_profiles) as parse:
            result = invoke_cli(models_registry, models_registry.main, ["shell", "--launch", "--task", "direct.test"],
                                os.environ, self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        parse.assert_called_once_with("claude:opus:high")

    def test_each_producer_launch_requires_the_one_valid_profile(self) -> None:
        for value, valid in (("claude:sonnet:high", True), ("codex:gpt-test:high", True),
                             (None, False), ("codex:unknown:invalid", False), ("sonnet:high", False)):
            with self.subTest(value=value):
                # A row for one producer does not change the launch settings.
                _ = write_registry(self.path, {"producer_defaults": {"model": value},
                                              "producers": {"morty": "claude:sonnet:max"}})
                if valid:
                    assert isinstance(value, str)
                    settings = models_registry.producer_launch_settings()
                    self.assertEqual(f"{settings.kind}:{settings.model}:{settings.effort}", value)
                else:
                    with self.assertRaises(ValueError):
                        _ = models_registry.producer_launch_settings()

    def test_cli_model_uses_the_worker_catalog_in_python_and_bash(self) -> None:
        from scripts.lint.memory_test_support import write_config_fixture

        _ = write_registry(self.path, {"assignments": {"cli": "claude"},
                                      "claude.agents": ExactRows({"sonnet": "high"})})
        pinned = write_registry(self.root / "worker.conf", {"assignments": {"cli": "claude"},
                                                           "claude.agents": ExactRows({"opus": "high"})})
        _ = write_config_fixture(self.root / "cli.conf", "merge_branch.claude.model=opus:high")
        with patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(pinned)}):
            expected = ("claude", "opus", "high", "")
            self.assertEqual(models_registry.launch_settings("cli", "merge_branch"), expected)
            self.assertEqual(self.shell_settings("cli", "merge_branch"), expected)

    def test_cli_launch_keeps_the_model_file_and_cli_choices_from_one_snapshot(self) -> None:
        _ = write_registry(self.path, {"assignments": ExactRows({})})
        cli = self.path.with_name("cli.conf")
        _ = cli.write_text(APPROVED_CLI_CHOICES)
        snapshot = models_registry.preview_snapshot()
        _ = write_registry(self.path, {"codex.agents": ExactRows({"gpt-other-sol": "high"})})
        _ = cli.write_text(APPROVED_CLI_CHOICES.replace("merge_branch.family=codex", "merge_branch.family=claude")
                           + "\nmerge_branch.claude.model=opus:high\n")
        expected = models_registry.LaunchSettings("codex", "gpt-test", "medium", "fast")
        configuration = models_registry.LaunchModelConfiguration(*snapshot)
        self.assertEqual(models_registry.launch_settings("cli", "merge_branch", configuration=configuration), expected)
        with patch.dict(os.environ, snapshot.environment(os.environ)):
            self.assertEqual(self.shell_settings("cli", "merge_branch"), expected)
        self.assertEqual(self.settings("cli", "merge_branch").kind, "claude")

    def test_approved_defaults_resolve_like_the_legacy_profiles(self) -> None:
        _ = write_registry(self.path, {
            "producer_defaults": {"model": "claude:fable:high"},
            "design_roles.codex": {"designer": "astra:xhigh", "reviewer": "astra:xhigh"},
            "direct.codex": {"impl": "sol", "test": "sol:high", "fix": "sol:high", "review": "sol:high"},
        })
        legacy = models_registry.preview_snapshot()
        converted = models_registry._role_migration_candidate(  # pyright: ignore[reportPrivateUsage]
            models_registry.ConfigurationPair(legacy.text, ""))
        _ = self.path.write_text(converted.models)
        approved = models_registry.preview_snapshot()
        for role in ("producer", "showrunner", "unit", "impl", "test", "fix", "review", "designer", "reviewer"):
            with self.subTest(role=role):
                old = models_registry.resolve_profile(role, "", "", "", "", legacy)
                new = models_registry.resolve_profile(role, "", "", "", "", approved)
                self.assertEqual(new.triple, old.triple)
                self.assertEqual(new.settings, old.settings)

    @staticmethod
    def namesake_units(name: str, *, phase: int = 1) -> staff.StaffSnapshot:
        parents = tuple(staff.StaffRow(staff.StaffId(f"i1716-registry-{phase}-{side}"),
                                       "test_showrunner" if name.startswith("i1716-") else "showrunner",
                                       side, staff.StaffRoot(),
                                      current_session=staff.StaffId(f"i1716-registry-{phase}-session-{side}"))
                        for side in ("east#1", "west%231"))
        units = tuple(staff.StaffRow(staff.StaffId(f"i1716-registry-{phase}-unit-{index}"), staff.admission_kind("unit", name), name,
                                    staff.ReportsTo(parent.id),
                                    current_session=staff.StaffId(f"i1716-registry-{phase}-session-unit-{index}"))
                      for index, parent in enumerate(parents))
        return staff.StaffSnapshot((*parents, *units))

    @staticmethod
    def unit_profile(owner: models_registry.ProfileOwner) -> models_registry.ResolvedProfile:
        return models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())

    def test_conditional_unit_edit_keeps_namesake_profiles_separate(self) -> None:
        name = "long.name #1=on % café"
        bare = f"unit.{registry_rows.encode_component(name)}.model"
        _ = write_registry(self.path, {"roles": {bare: "claude:sonnet:high"}})
        record = self.namesake_units(name)
        east = models_registry.resolve_profile_owner("unit", record.rows[2].id, record)
        west = models_registry.resolve_profile_owner("unit", f"west%231/{name}", record)
        before = self.unit_profile(west)
        with self.assertRaisesRegex(ValueError, "east#1.*i1716-registry-1-unit-0.*west%231.*i1716-registry-1-unit-1"):
            _ = models_registry.resolve_profile_owner("unit", name, record)
        base = models_registry.preview_snapshot()
        for row, parent in zip(record.rows[2:], record.rows[:2], strict=True):
            with self.subTest(parent=parent.name):
                unverified = models_registry.resolve_profile("unit", row.name, parent.name, row.id, "", base)
                self.assertEqual(unverified, self.unit_profile(east))
        profile = models_registry.role_profile("codex", "gpt-test", "medium")
        edit = models_registry.prepare_profile_edit("unit", east, "", base, profile)
        _ = models_registry.apply_profile_edit(edit, east)
        self.assertEqual(registry_rows.parse_role_key(self.unit_profile(east).key).components, ("east#1", name))
        self.assertEqual(self.unit_profile(east).triple, profile)
        self.assertEqual(self.unit_profile(west).settings, before.settings)

    def test_enrolled_test_unit_does_not_use_a_live_namesakes_keys(self) -> None:
        record = self.namesake_units("duplicate")
        live_parent, test_parent, live, test = record.rows
        test_parent = replace(test_parent, kind="test_showrunner", name=live_parent.name)
        test = replace(test, kind="test_unit")
        record = staff.StaffSnapshot((live_parent, test_parent, live, test))
        bare = "unit.duplicate.model"
        qualified = "unit.east%231/duplicate.model"
        _ = write_registry(self.path, {"roles": {"unit.model": "claude:opus:high", bare: "claude:opus:medium",
                                                qualified: "claude:sonnet:high"}})
        live_owner = models_registry.resolve_profile_owner("unit", live.id, record)
        test_owner = models_registry.resolve_profile_owner("unit", test.id, record)
        self.assertEqual(self.unit_profile(test_owner).key, "unit.model")
        live_profile = self.unit_profile(live_owner)
        self.assertEqual(live_profile.key, qualified)

        profile = models_registry.parse_role_profile("codex:gpt-test:high")
        edit = models_registry.prepare_profile_edit("unit", test_owner, "", models_registry.preview_snapshot(), profile)
        saved = models_registry.apply_profile_edit(edit, test_owner)
        values = registry_rows.role_values(saved.text)
        self.assertEqual(values["roles", bare], "claude:opus:medium")
        self.assertEqual(values["roles", qualified], "claude:sonnet:high")
        self.assertEqual(values["roles", test_owner.key], profile.value())
        self.assertEqual(self.unit_profile(live_owner).triple, live_profile.triple)
        renamed = replace(test, name="renamed-test")
        renamed_owner = models_registry.resolve_profile_owner("unit", test.id, replace(record, rows=(*record.rows[:3], renamed)))
        self.assertEqual(renamed_owner.key, test_owner.key)
        self.assertEqual(self.unit_profile(renamed_owner).triple, profile)

    def test_test_unit_pilot_does_not_rekey_a_live_namesake(self) -> None:
        name = "i1716-registry-7-test-pilot"
        record = self.namesake_units(name, phase=7)
        live_parent, test_parent, live, test = record.rows
        live_parent = replace(live_parent, kind="showrunner")
        live = replace(live, kind="unit")
        before_enrollment = staff.StaffSnapshot((live_parent, test_parent, live))
        record = replace(before_enrollment, rows=(*before_enrollment.rows, test))
        bare = f"unit.{name}.model"
        _ = write_registry(self.path, {"roles": {bare: "claude:sonnet:high"}})
        owner = models_registry.prospective_unit_owner(name, test_parent.id, "pilot-intent", before_enrollment)
        profile = models_registry.parse_role_profile("codex:gpt-test:high")
        edit = models_registry.prepare_pilot_profile_edit(owner, models_registry.preview_snapshot(), profile)
        saved = models_registry.apply_profile_edit(edit, owner)
        self.assertEqual(registry_rows.role_values(saved.text)["roles", bare], "claude:sonnet:high")
        test_owner = models_registry.resolve_profile_owner("unit", test.id, record)
        self.assertEqual(self.unit_profile(test_owner).triple, profile)

    def test_snapshot_refuses_a_malformed_role_key_in_an_incomplete_registry(self) -> None:
        for key, value in (("unit%2Epilot", "claude:opus:high"), ("unit.compact_windw", "300000")):
            with self.subTest(key=key):
                _ = write_registry(self.path, {"roles": ExactRows({key: value})})
                with self.assertRaisesRegex(ValueError, f"invalid role key {re.escape(repr(key))}"):
                    _ = models_registry.preview_snapshot()

    def test_role_keys_round_trip_canonical_addresses(self) -> None:
        cases: tuple[tuple[str, registry_rows.RoleKind, tuple[str, ...], registry_rows.RoleSettingName], ...] = (
            ("producer.model", "producer", (), "model"),
            ("showrunner.ops%231%3Don.model", "showrunner", ("ops#1=on",), "model"),
            ("unit.east%2F1/caf%C3%A9%25.service_tier", "unit", ("east/1", "café%"), "service_tier"),
            ("unit.compact_window", "unit", (), "compact_window"),
            ("showrunner.code_mode", "showrunner", (), "code_mode"),
        )
        for key, role, components, setting in cases:
            with self.subTest(key=key):
                parsed = registry_rows.parse_role_key(key)
                self.assertEqual((parsed.role, parsed.components, parsed.setting), (role, components, setting))
                self.assertEqual(parsed.encoded(), key)
        for key in ("unit", "unit.east", "unit.east/color.unknown", "producer.east/west.model"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"invalid role key {re.escape(repr(key))}"):
                _ = registry_rows.parse_role_key(key)
        for component in ("%63opy", "caf%c3%a9"):
            with (self.subTest(component=component),
                  self.assertRaisesRegex(ValueError, f"noncanonical role key component {re.escape(repr(component))}")):
                _ = registry_rows.parse_role_key(f"unit.east/{component}.model")

    def test_role_setting_prefers_the_instance_then_the_role(self) -> None:
        _ = write_registry(self.path, {"roles": {
            "unit.model": "claude:opus:high",
            "unit.east%231/duplicate.model": "codex:gpt-test:medium",
            "unit.service_tier": "flex",
            "unit.east%231/duplicate.service_tier": "fast",
            "unit.compact_window": "283800",
            "unit.code_mode": "false",
            "unit.east%231/duplicate.code_mode": "true",
        }})
        snapshot = models_registry.preview_snapshot()
        cases: tuple[tuple[registry_rows.RoleSettingName, str, str], ...] = (
            ("model", "codex:gpt-test:medium", "claude:opus:high"),
            ("service_tier", "fast", "flex"),
            ("code_mode", "true", "false"),
        )
        for setting, named, default in cases:
            with self.subTest(setting=setting):
                self.assertEqual(models_registry.role_setting(snapshot, "unit", ("east#1", "duplicate"), setting),
                                 models_registry.RoleSettingValue(named, f"unit.east%231/duplicate.{setting}"))
                self.assertEqual(models_registry.role_setting(snapshot, "unit", ("west", "duplicate"), setting),
                                 models_registry.RoleSettingValue(default, f"unit.{setting}"))
                self.assertIsInstance(models_registry.role_setting(snapshot, "showrunner", "west", setting),
                                      models_registry.RoleSettingAbsent)
        self.assertEqual(models_registry.role_setting(snapshot, "unit", "", "compact_window"),
                         models_registry.RoleSettingValue("283800", "unit.compact_window"))
        self.assertIsInstance(models_registry.role_setting(snapshot, "showrunner", "", "compact_window"),
                              models_registry.RoleSettingAbsent)

    def test_prospective_unit_moves_the_existing_override_before_enrollment(self) -> None:
        name = "duplicate"
        records = self.namesake_units(name)
        before_enrollment = staff.StaffSnapshot(records.rows[:3])
        _ = write_registry(self.path, {"roles": {"unit.duplicate.model": "claude:sonnet:high"}})
        intent = "i1716-registry-1-launch-west"
        owner = models_registry.prospective_unit_owner(name, records.rows[1].id, intent, before_enrollment)
        snapshot = models_registry.preview_snapshot()
        profile = models_registry.role_profile("codex", "gpt-test", "high")
        edit = models_registry.prepare_profile_edit("unit", owner, "", snapshot, profile)
        _ = write_registry(self.path, {"production.claude": {"director": "opus:high"}}, update=True)
        concurrent_text = self.path.read_text()
        with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
            _ = models_registry.apply_profile_edit(edit, owner)
        self.assertEqual(self.path.read_text(), concurrent_text)
        edit = models_registry.prepare_profile_edit("unit", owner, "", models_registry.preview_snapshot(), profile)
        _ = models_registry.apply_profile_edit(edit, owner)
        east = models_registry.resolve_profile_owner("unit", records.rows[2].id, records)
        west = models_registry.resolve_profile_owner("unit", records.rows[3].id, records)
        self.assertEqual(self.unit_profile(east).triple, models_registry.role_profile("claude", "sonnet", "high"))
        self.assertEqual(self.unit_profile(west).triple, profile)

    def test_second_unit_inherits_after_a_rekey_preserves_the_first_override(self) -> None:
        name = "i1716-registry-5-namesake"
        records = self.namesake_units(name, phase=5)
        before_enrollment = staff.StaffSnapshot(records.rows[:3])
        bare = f"unit.{name}.model"
        bare_tier = f"unit.{name}.service_tier"
        _ = write_registry(self.path, {"roles": {"unit.model": "claude:opus:high", bare: "codex:gpt-test:",
                                                bare_tier: "flex"}})
        intent = "i1716-registry-5-launch-west"
        owner = models_registry.prospective_unit_owner(name, records.rows[1].id, intent, before_enrollment)
        edit = models_registry.prepare_unit_rekey(owner, models_registry.preview_snapshot())
        _ = write_registry(self.path, {"roles": {bare: "codex:gpt-test:high"}}, update=True)
        concurrent_text = self.path.read_text()
        with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
            _ = models_registry.apply_unit_rekey(edit, owner)
        self.assertEqual(self.path.read_text(), concurrent_text)
        _ = write_registry(self.path, {"roles": {bare: "codex:gpt-test:"}}, update=True)
        fresh = models_registry.prepare_unit_rekey(owner, models_registry.preview_snapshot())
        rival = replace(records.rows[2], id=staff.StaffId("i1716-registry-5-rival"))
        changed = models_registry.prospective_unit_owner(
            name, records.rows[1].id, intent, staff.StaffSnapshot((*records.rows[:2], rival)))
        with self.assertRaisesRegex(ValueError, "ownership.*changed after preview"):
            _ = models_registry.apply_unit_rekey(fresh, lambda: changed)
        saved = models_registry.apply_unit_rekey(fresh, owner)
        self.assertNotIn(bare, models_registry.parse_registry(saved.text)["roles"])
        self.assertNotIn(bare_tier, models_registry.parse_registry(saved.text)["roles"])
        east = models_registry.resolve_profile_owner("unit", records.rows[2].id, records)
        west = models_registry.resolve_profile_owner("unit", records.rows[3].id, records)
        self.assertEqual(self.unit_profile(east).settings, ("codex", "gpt-test", "", "flex"))
        self.assertIsInstance(self.unit_profile(east).triple.effort, models_registry.NativeDefaultEffort)
        self.assertEqual(self.unit_profile(west).settings, ("claude", "opus", "high", ""))
        self.assertEqual(self.unit_profile(west).key, "unit.model")

    def test_launch_settings_match_shell_role_resolution_and_tier_precedence(self) -> None:
        # Neither resolver has a branch for one key name, so each section checks one or two keys.
        # Each case starts the shell resolver's registry reader once.
        for family in ("codex", "claude"):
            for section, keys, reference_section in (
                ("direct", ("impl", "review"), "direct"),
                ("design_roles", ("designer",), "design_roles"),
                ("producer_defaults", ("model",), "producer_defaults"),
            ):
                for key in keys:
                    reference_key = key if reference_section == section else "impl"
                    for tier in ("", "fast", "flex", "default", "pace"):
                        with self.subTest(family=family, section=section, key=key, tier=tier):
                            _ = write_registry(self.path, {
                                "assignments": {reference_section: family},
                                f"{reference_section}.{family}": {
                                    reference_key: "gpt-test:medium" if family == "codex" else "sonnet:max"},
                                "producer_defaults": {"model": f"{family}:gpt-test:medium" if family == "codex"
                                                      else f"{family}:sonnet:max"},
                                **{f"{role}.options": {"codex_service_tier": "flex",
                                                      f"codex_service_tier.{role_key}": tier or None}
                                   for role, role_key in ((section, key), (reference_section, reference_key))},
                            })
                            settings = self.settings(section, key)
                            self.assertEqual((settings.kind, settings.model, settings.effort, settings.service_tier),
                                             self.shell_settings(reference_section, reference_key))

    def test_registry_changes_affect_the_next_launch(self) -> None:
        from scripts.lib import models_registry

        _ = write_registry(self.path, {"assignments": {"direct": "codex"}})
        first = models_registry.launch_settings("direct", "impl")
        _ = write_registry(self.path, {"assignments": {"direct": "claude"},
                                      "direct.claude": {"impl": "sonnet:max"}})
        second = models_registry.launch_settings("direct", "impl")
        self.assertNotEqual((first.kind, first.model), (second.kind, second.model))
        self.assertEqual((second.kind, second.model, second.effort, second.service_tier),
                         self.shell_settings("direct", "impl"))

        configuration = models_registry.launch_configuration(os.environ)
        _ = write_registry(self.path, {"assignments": {"direct": "codex"}})
        for inherited, expected in ((False, first), (True, second)):
            environment = configuration.environment(os.environ) if inherited else dict(os.environ)
            with self.subTest(inherited=inherited), patch.dict(os.environ, environment):
                self.assertEqual(models_registry.launch_settings("direct", "impl"), expected)

    def test_launch_settings_starts_no_python_registry_process(self) -> None:
        _ = write_registry(self.path, {
            "assignments": {"producer_defaults": "claude"},
            "producer_defaults.claude": {"model": "fable:max"},
            "producer_defaults": {"model": "claude:fable:max"},
        })
        text = self.path.read_text()
        _ = cast(object, self.enterContext(patch.dict(os.environ, claude_catalog_environment(
            self.root / "claude-config", {"fable": "claude-fable-fixture-current"}))))
        log = self.root / "python-processes"
        probe = self.root / "process-probe"
        probe.mkdir()
        _ = (probe / "sitecustomize.py").write_text(
            "import sys\n"
            + f"with open({str(log)!r}, 'a') as output: output.write(sys.argv[0] + '\\n')\n")
        for comment_length, section, key, expected_model, role_rows in (
            (0, "direct", "impl", "gpt-test", ""),
            (70_000, "direct", "impl", "gpt-test", ""),
            (0, "producer_defaults", "model", "fable", ""),
            (0, "direct", "impl", "gpt-test",
             "\n[roles]\nworker.implement.model=codex:gpt-test:high\nworker.service_tier=flex\n"),
        ):
            with self.subTest(comment_length=comment_length, section=section, key=key, role_rows=role_rows):
                _ = self.path.write_text("#" + "x" * comment_length + "\n" + text + role_rows)
                _ = log.write_text("")
                with patch.dict(os.environ, {"PYTHONPATH": str(probe) + os.pathsep + os.environ.get("PYTHONPATH", "")}):
                    settings = self.settings(section, key)
                    self.assertEqual(log.read_text(), "")
                    shell = self.shell_settings(section, key)
                self.assertEqual(settings.model, expected_model)
                self.assertEqual(tuple(settings), shell)
                self.assertEqual([Path(line).name for line in log.read_text().splitlines()], ["models_registry.py"])

    def test_invalid_launch_rows_fail_before_a_launcher_can_use_them(self) -> None:
        cases: tuple[tuple[str, str, RegistryOverrides], ...] = (
            ("direct", "impl", {"direct.codex": {"impl": "missing-agent:high"}}),
            ("direct", "impl", {"direct.codex": {"impl": "gpt-test:invalid-effort"}}),
            ("direct", "impl", {"direct.codex": {"impl": None}}),
            ("direct", "impl", {"assignments": {"direct": "unknown-family"}}),
            ("direct", "impl", {"direct.options": {"codex_service_tier": "unknown-tier"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "codex:missing-agent:high"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "codex:gpt-test:invalid-effort"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": None}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "unknown-family:gpt-test:high"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "codex:gpt-test"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "codex:gpt-test:"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "codex::high"}}),
            ("producer_defaults", "model", {"producer_defaults": {"model": "codex:gpt-test:high:extra"}}),
        )
        for section, key, rows in cases:
            with self.subTest(section=section, key=key, rows=rows):
                _ = write_registry(self.path, rows)
                with self.assertRaises(ValueError):
                    _ = self.settings(section, key)

    def test_compact_windows_give_only_a_role_with_a_key_its_window(self) -> None:
        _ = write_registry(self.path, {"roles": {"producer.compact_window": "300000"}})
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(models_registry.compact_window_arguments("producer"), ["--autocompact", "300000"])
            for role in ("unit", "showrunner", "worker"):
                with self.subTest(role=role):
                    self.assertEqual(models_registry.compact_window_arguments(role), [])
        self.assertEqual(errors.getvalue(), "")
        _ = write_registry(self.path, {"roles": {}})
        self.assertEqual(models_registry.compact_window_arguments("producer"), [])

    def test_save_automatic_compact_window_keeps_a_concurrent_role_edit(self) -> None:
        before = "[compact_windows]\nproducer=400000\nunit=283800\n"
        _ = self.path.write_text(before, encoding="utf-8")

        def read_before_edit(path: Path) -> str:
            _ = path.write_text(before.replace("283800", "308000"), encoding="utf-8")
            return before

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.path)}),
              patch.object(models_registry, "registry_text", side_effect=read_before_edit)):
            saved = models_registry.save_compact_window("producer", models_registry.AutomaticWindow.AUTO)

        self.assertEqual(saved.text, self.path.read_text(encoding="utf-8"))
        self.assertEqual(models_registry.checked_compact_windows(saved.text), {"producer": "auto", "unit": "308000"})

    def test_save_automatic_compact_window_preserves_the_approved_role_format(self) -> None:
        before = ("[roles]\nunit=claude:opus:high\n\n"
                  "[compact_windows]\nunit=300000\nunit.east/duplicate=320000\n")
        _ = self.path.write_text(before, encoding="utf-8")

        with patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.path)}):
            saved = models_registry.save_compact_window("unit", models_registry.AutomaticWindow.AUTO)
            configuration = models_registry.current_launch_snapshot()

        self.assertEqual(saved.text, self.path.read_text(encoding="utf-8"))
        self.assertEqual(registry_rows.parse_registry(saved.text), {
            "roles": {"unit": "claude:opus:high"},
            "compact_windows": {"unit": "auto", "unit.east/duplicate": "320000"},
        })
        self.assertEqual(models_registry.compact_window_arguments("unit", configuration=configuration), [])
        self.assertEqual(models_registry.compact_window_arguments("unit", instance=("east", "duplicate"),
                         configuration=configuration), ["--autocompact", "320000"])

    def test_a_bad_compact_window_prints_one_anomaly_and_keeps_the_settings_json_window(self) -> None:
        from scripts.lib.test_names import fixture_names

        for value in ("", "30k", "3e5", "-300000", "300000.5", "99999", "1000001", "large", "0300000"):
            with self.subTest(value=value):
                _ = write_registry(self.path, {"compact_windows": {"producer": value}})
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(models_registry.compact_window_arguments("producer"), [])
                lines = errors.getvalue().splitlines()
                self.assertEqual(len(lines), 1, lines)
                self.assertTrue(lines[0].startswith(f"anomaly: {self.path}: compact_windows.producer: "), lines[0])
                self.assertIn("--autocompact", lines[0])
                self.assertTrue(lines[0].endswith("Use the settings.json window."), lines[0])
        for value, expected in (("100000", "100000"), ("1000000", "1000000"), ("300K", "300k"), ("1m", "1M")):
            with self.subTest(value=value):
                _ = write_registry(self.path, {"compact_windows": {"producer": value}})
                self.assertEqual(models_registry.compact_window_arguments("producer"), ["--autocompact", expected])
        _ = write_registry(self.path, {"compact_windows": {"producer": "auto", "unknown": "300k"}})
        with (patch.object(names, "runtime_names", return_value=fixture_names(worker="operator")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(models_registry.compact_window_arguments("producer"), [])
        self.assertEqual(errors.getvalue().splitlines(), [
            f"anomaly: {self.path}: compact_windows.unknown: no role has this name. "
            + "Use producer, showrunner, unit, worker (operator)."])

    def test_compact_window_validation_names_the_saved_row(self) -> None:
        for section, key in (("compact_windows", "unit"), ("roles", "unit.compact_window")):
            with self.subTest(section=section, key=key):
                _ = write_registry(self.path, {section: {key: "bad"}})
                with self.assertRaisesRegex(ValueError, rf"^\[{section}\] {re.escape(key)}: --autocompact "):
                    _ = models_registry.checked_compact_windows(self.path.read_text(encoding="utf-8"))


@final
class Arguments(argparse.Namespace):
    path: Path = Path()
    rows: list[str] = []
    replace_section: list[str] = []
    bare_row: list[str] = []
    update: bool = False
    replace_provided_sections: bool = False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("path", type=Path)
    _ = parser.add_argument("rows", nargs="*", help="section/key=value; omit =value to delete")
    _ = parser.add_argument("--replace-section", action="append", default=[])
    _ = parser.add_argument("--bare-row", action="append", default=[], help="section/key without a value")
    _ = parser.add_argument("--update", action="store_true")
    _ = parser.add_argument("--replace-provided-sections", action="store_true",
                            help="replace the supplied sections for closed catalog/sweep scenarios")
    args = Arguments()
    _ = parser.parse_intermixed_args(namespace=args)
    rows: dict[str, dict[str, str | None]] = {}
    for argument in args.rows:
        address, separator, value = argument.partition("=")
        section, key = address.rsplit("/", 1)
        rows.setdefault(section, {})[key] = value if separator else None
    if args.replace_provided_sections:
        args.replace_section.extend(rows)
    _ = write_registry(args.path, rows, replace_sections=args.replace_section, update=args.update,
                       bare_rows=args.bare_row)


if __name__ == "__main__":
    main()

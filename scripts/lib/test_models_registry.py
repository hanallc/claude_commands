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
from contextlib import ExitStack, contextmanager, redirect_stderr
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO, cast, final, override
from unittest.mock import patch
from uuid import uuid4

from scripts.lib import land_main, live_settings, main_push_lock, models_registry, names, registry_rows, waiting_rows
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
    """Merge row overrides. ExactRows replaces the entire section."""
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


def use_default_code_mode() -> None:
    """Remove `[code_mode]` from the selected fixture registry. A missing value gives Code Mode."""
    from scripts.lib import models_registry

    _ = write_registry(models_registry.registry_path(), replace_sections=("code_mode",), update=True)


@contextmanager
def unchanged_profile(test: unittest.TestCase, registry: Path, *, rename: bool = False,
                      locked_member: str = "", demotion: bool = False) -> Generator[None]:
    """Observe registry writes, receipt scans, lock files and child commands during a staff edit."""
    from scripts.accounts import role_map

    record = staff.record_path()
    folder = record.with_name(record.name + "-profiles")

    def snapshot() -> tuple[int, int, int, int, bytes, dict[Path, bytes]]:
        info = registry.stat()
        receipts = {path: path.read_bytes() for path in folder.glob("*.json")}
        return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, registry.read_bytes(), receipts

    before = snapshot()
    selection = role_map.groups_file().with_suffix(".lock")
    with (patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened,
          patch.object(Path, "glob", autospec=True, side_effect=Path.glob) as scans,
          patch.object(subprocess, "run", wraps=subprocess.run) as commands):
        yield
    test.assertEqual(snapshot(), before)
    paths = [cast(Path, call.args[0]) for call in opened.call_args_list]
    staff_lock = record.with_name(record.name + ".lock")
    test.assertIn(staff_lock, paths)
    if locked_member:
        row_lock = record.parent / "rows" / f"{locked_member}.lock"
        test.assertLess(paths.index(row_lock), paths.index(staff_lock))
    elif demotion:
        test.assertLess(paths.index(record.with_name("operation.lock")), paths.index(staff_lock))
        test.assertEqual(paths.count(staff_lock), 2)
    else:
        test.assertEqual(paths.count(staff_lock), 1)
    test.assertNotIn(selection, paths)
    test.assertNotIn(registry.with_name(registry.name + ".lock"), paths)
    test.assertNotIn("models-config.publish.lock", [path.name for path in paths])
    test.assertEqual(any(call.args[0] == folder for call in scans.call_args_list), rename)
    for call in commands.call_args_list:
        args = cast(Sequence[str], call.args[0])
        test.assertNotIn("fetch", args)
        test.assertNotEqual(Path(args[0]).name, "gh")
        test.assertNotIn("github.com", str(args))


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
    def test_cast_saves_the_live_row_during_a_merge(self) -> None:
        from scripts.agents import cast as producer_cast

        path = write_registry(self.repo / "config/models.conf", {"roles": {"producer": "claude:opus:high"}})
        self.seed()
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        line = "producer.dwight=codex:gpt-test:medium"
        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as save,
              patch("builtins.print") as output):
            row = registry_rows.RowChange("roles", "producer.dwight", line)
            with main_push_lock.merge_lock(self.repo, "cast-test"):
                configuration = producer_cast.save_profile(models_registry.prepare_cast_profile(
                    models_registry.current_launch_snapshot(), row))
                _ = producer_cast.save_profile(models_registry.prepare_cast_profile(
                    models_registry.current_launch_snapshot(), row))
                save.assert_called_once()
                self.assertTrue(save.call_args.kwargs["publish_conditionally"])
                output.assert_any_call("The producer.dwight row is live now. The running merge publishes it to main.")
                self.assertIn(line, path.read_text())
                self.assertEqual(configuration.text, path.read_text())
                self.assertNotIn(line, self.git("show", "HEAD:config/models.conf").stdout)
            self.assertTrue(models_registry.publish_pending(path))
            self.assertIn(line, self.git("show", "origin/main:config/models.conf").stdout)

    def test_migration_reconcile_receipt_clears_the_pending_mac(self) -> None:
        config = self.repo / "config"
        registry = write_registry(config / "models.conf")
        cli = self.write(config / "cli.conf", "interactive.family=codex\ninteractive.codex.model=gpt-test:high\n")
        _ = self.write(config / "machines.conf", """\
aliases=natedev mac
natedev.platform=linux
natedev.hosts=natedev
mac.platform=darwin
mac.hosts=mac-fixture.local
""")
        self.seed()
        parent = self.git("rev-parse", "HEAD").stdout.strip()
        mac = self.root / "mac"
        _ = self.git("clone", "--quiet", "--branch", "main", str(self.remote), str(mac))
        _ = write_registry(registry, {'roles': {'producer': 'claude:fable:high'}}, update=True)
        _ = self.write(cli, "interactive.family=codex\ninteractive.codex.model=gpt-test:medium\n")
        _ = self.git("commit", "-qam", "Publish role settings")
        _ = self.git("push", "-q", "origin", "main")
        revision = self.git("rev-parse", "HEAD").stdout.strip()
        pair = models_registry.ConfigurationPair(registry.read_text(), cli.read_text())
        journal = self.repo / ".git/role-migration-fixture.json"
        pending = models_registry.MigrationJournalEntry(
            "fixture", "main", parent, pair.hashes, ("", ""), revision, parent, ("mac",))
        pending.write(journal)
        self.environment.update(CONF_DIR=str(config), XDG_STATE_HOME=str(self.home / "state"))
        mac_environment = {**self.environment, "CONF_DIR": str(mac / "config"), "XDG_STATE_HOME": str(self.root / "mac-state")}
        delivered = invoke_cli(models_registry, models_registry.main,
                               ["migration-reconcile", "--migration-target", revision, "--host", "mac-fixture.local"],
                               mac_environment, mac)
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        self.assertEqual((mac / "config/models.conf").read_text(), pair.models)
        self.assertEqual((mac / "config/cli.conf").read_text(), pair.cli)
        self.assertEqual(models_registry.MigrationJournalEntry.read(journal), pending)
        receipt = self.write(self.root / "mac-receipt.json", delivered.stdout)
        imported = invoke_cli(models_registry, models_registry.main, ["migration-reconcile", "--migration-proof", str(receipt)],
                              self.environment, self.repo)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertEqual(models_registry.MigrationJournalEntry.read(journal), pending._replace(pending_hosts=()))

    def test_migration_receipt_uses_the_local_catalog(self) -> None:
        _ = write_registry(self.repo / "config/models.conf", {
            "codex.agents": {"gpt-6.2-sol": "high", "gpt-6.3-sol": "high"},
            "codex.families": {"sol": "gpt-6.2-sol"},
        })
        _ = self.write(self.repo / "config/cli.conf", "interactive.family=codex\ninteractive.codex.model=sol:high\n")
        cache = self.write(self.root / "models_cache.json", json.dumps({"models": [
            {"slug": slug, "visibility": "list"} for slug in ("gpt-6.2-sol", "gpt-6.3-sol")]}))
        self.seed()
        environment = {**self.environment, "CODEX_MODELS_CACHE_FILE": str(cache), "XDG_STATE_HOME": str(self.home / "state")}
        with patch.dict(os.environ, environment, clear=True):
            receipt = models_registry.reconcile_role_migration(self.repo, "HEAD", "fixture-east")
        selection = receipt.cli_selections["cli.interactive"]
        self.assertEqual(selection.profile.value(), "codex:gpt-6.3-sol:high")

    def test_cli_tier_ignores_dormant_registry_rows(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {
        })
        cli = self.write(path.with_name("cli.conf"), "# one of: claude, codex\nmerge_branch.family=codex\n")
        environment = {**self.environment, "CONF_DIR": str(path.parent), "MODELS_CONFIG_FILE": str(path)}
        for cli_tier, active in (("", ""), ("# one of: default, flex, fast\nmerge_branch.codex.service_tier=flex\n", "flex")):
            with self.subTest(active=active):
                _ = self.write(cli, "# one of: claude, codex\nmerge_branch.family=codex\n" + cli_tier)
                for task, tier in (("interactive", ""), ("merge_branch", active)):
                    result = invoke_cli(models_registry, models_registry.main, ["cli-tier", "--task", task],
                                        environment, self.repo)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertEqual(result.stdout.strip(), tier)

    def test_a_profile_edit_during_a_merge_is_live_at_once_and_the_merge_publishes_it(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {'roles': {'designer': 'codex:gpt-test:high'}})
        self.seed()
        base = path.read_text()
        owner = models_registry.resolve_profile_owner("designer", "i1716-registry-1-layout", staff.StaffSnapshot(()))
        replacement = models_registry.role_profile("claude", "opus", "high")
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path):
            edit = models_registry.prepare_profile_edit("designer", owner, "", models_registry.preview_snapshot(),
                                                        replacement)
            row = owner.key.removesuffix(".model")
            with main_push_lock.merge_lock(self.repo, "registry-test"):
                saved = models_registry.apply_profile_edit(edit, owner)
                self.assertEqual((saved.publication, saved.detail),
                                 (models_registry.RegistryPublication.DEFERRED, "the running merge adds the rows to main"))
                self.assertEqual(models_registry.parse_registry(path.read_text())["roles"][row],
                                 f"{replacement.value()}, codex:gpt-test:high")
                self.assertEqual(self.git("show", "origin/main:config/models.conf").stdout, base)
            self.assertTrue(models_registry.publish_pending(path))
        remote = models_registry.parse_registry(self.git("show", "origin/main:config/models.conf").stdout)
        self.assertEqual(remote["roles"][row], f"{replacement.value()}, codex:gpt-test:high")

    def test_prune_clears_the_retired_key_only_when_the_merge_takes_the_removal(self) -> None:
        key = "producer.desk.model"
        record = staff.StaffSnapshot((), retired_test_model_keys=frozenset({key}))
        path = write_registry(self.repo / "config/models.conf", {"roles": {"producer.desk": "claude:opus:high"}})
        self.seed()
        before = path.read_text()
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}

        def prune() -> None:
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=lambda _key, _value, _record: False)

        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=True),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(staff, "clear_retired_test_model_keys") as clear):
            with patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "later"}), self.assertRaisesRegex(OSError, "MODELS_CONFIG_PUBLISH"):
                prune()
            self.assertEqual(path.read_text(), before)
            for status in (models_registry.RegistryPublication.DEFERRED, models_registry.RegistryPublication.UNCONFIRMED):
                saved = models_registry.SavedRegistry(before, False, status, "publication pending")
                with (self.subTest(status=status), patch.object(models_registry, "save_registry", return_value=saved),
                      self.assertRaisesRegex(OSError, "publication pending")):
                    prune()
            clear.assert_not_called()
            with ExitStack() as merge:
                merge.enter_context(main_push_lock.merge_lock(self.repo, "prune-test"))

                def stop_merge(_repo: Path, _branch: str) -> str:
                    merge.close()
                    return self.git("rev-parse", "origin/main").stdout.strip()

                with (patch.object(models_registry, "_fetch", side_effect=stop_merge),
                      self.assertRaisesRegex(OSError, "No merge will publish")):
                    prune()
                clear.assert_not_called()
                self.assertNotIn(("roles", key), registry_rows.role_values(path.read_text()))
            with main_push_lock.merge_lock(self.repo, "prune-test"):
                def restore_profile(_repo: Path, _branch: str) -> str:
                    write_text_atomic(path, before)
                    return self.git("rev-parse", "HEAD").stdout.strip()

                with (patch.object(models_registry, "_fetch", side_effect=restore_profile),
                      self.assertRaisesRegex(OSError, "The model registry kept changing")):
                    prune()
                clear.assert_not_called()
                prune()
                clear.assert_called_once_with(frozenset({key}))
                self.assertNotIn(("roles", key), registry_rows.role_values(path.read_text()))
                publication = live_settings.publish_in_merge(self.repo)
                self.assertFalse(publication.failed, publication.lines)
        shared = self.git("--git-dir", str(self.remote), "show", "main:config/models.conf").stdout
        self.assertNotIn(("roles", key), registry_rows.role_values(shared))

    def test_prune_keeps_the_key_when_a_merge_cannot_publish_the_removal(self) -> None:
        self.check_prune_behind_main(during_merge=True)

    def test_prune_finds_a_retired_profile_only_on_remote_main(self) -> None:
        self.check_prune_behind_main(during_merge=False)

    def check_prune_behind_main(self, *, during_merge: bool) -> None:
        key = "producer.desk.model"
        record = staff.StaffSnapshot((), retired_test_model_keys=frozenset({key}))
        path = write_registry(self.repo / "config/models.conf")
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        _ = write_registry(path, {"roles": {"producer.desk": "claude:opus:high"}}, update=True)
        profile = path.read_text()
        _ = self.git("commit", "-qam", "Add the retired profile")
        _ = self.git("push", "-q", "origin", "main")
        _ = self.git("reset", "--hard", original)
        _ = self.git("update-ref", "refs/remotes/origin/main", original)
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}

        def prune() -> None:
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=lambda _key, _value, _record: False)

        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=True),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(staff, "clear_retired_test_model_keys") as clear):
            if during_merge:
                write_text_atomic(path, profile)
                with main_push_lock.merge_lock(self.repo, "prune-test"):
                    with self.assertRaisesRegex(OSError, "merge cannot publish"):
                        prune()
                    self.assertNotIn(("roles", key), registry_rows.role_values(path.read_text()))
                    with self.assertRaisesRegex(OSError, "merge cannot publish"):
                        prune()
                clear.assert_not_called()
            prune()
            clear.assert_called_once_with(frozenset({key}))
        shared = self.git("--git-dir", str(self.remote), "show", "main:config/models.conf").stdout
        self.assertNotIn(("roles", key), registry_rows.role_values(shared))

    def test_pending_showrunner_removal_cannot_hide_a_worker_only_on_main(self) -> None:
        self.check_retired_worker_on_main(during_merge=True)

    def test_fast_forward_removes_the_new_model_for_the_same_retired_worker(self) -> None:
        self.check_retired_worker_on_main(during_merge=False)

    def check_retired_worker_on_main(self, *, during_merge: bool) -> None:
        owner = staff.StaffRow(staff.StaffId("desk-owner"), "test_showrunner", "desk", staff.StaffRoot(),
                               current_session=staff.StaffId("owner-session"))
        worker = staff.StaffRow(staff.StaffId("desk-worker"), "test_worker", "seat", staff.ReportsTo(owner.id),
                                current_session=staff.StaffId("worker-session"))
        worker_key = f"worker.{worker.id}"
        owner_key = f"showrunner.{owner.name}"
        path = write_registry(self.repo / "config/models.conf", {
            "roles": {owner_key if during_merge else worker_key: "claude:opus:high"}})
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        _ = write_registry(path, {"roles": {worker_key: "claude:sonnet:high"}}, update=True)
        _ = self.git("commit", "-qam", "Update the worker profile")
        _ = self.git("push", "-q", "origin", "main")
        _ = self.git("reset", "--hard", original)
        record = staff.StaffSnapshot(())
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}

        def retire() -> None:
            models_registry.remove_retired_models((owner, worker), frozenset({worker.id}),
                                                      pilot_reserved=lambda _key, _value, _record: False)

        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=True),
              patch.object(staff, "local_snapshot", return_value=record)):
            if during_merge:
                with main_push_lock.merge_lock(self.repo, "retirement-test"), self.assertRaisesRegex(OSError, "merge cannot publish"):
                    retire()
                self.assertNotIn(owner_key, models_registry.parse_registry(path.read_text())["roles"])
            retire()
        shared = self.git("--git-dir", str(self.remote), "show", "main:config/models.conf").stdout
        roles = models_registry.parse_registry(shared)["roles"]
        self.assertNotIn(worker_key, roles)
        self.assertNotIn(owner_key, roles)
        subject = self.git("--git-dir", str(self.remote), "log", "-1", "--format=%s", "main").stdout.strip()
        self.assertEqual(subject, "config(models): remove retired test model rows")

    def test_prune_rechecks_the_worker_after_a_merge_advances_head(self) -> None:
        worker = staff.StaffId("retired-worker")
        key = f"worker.{worker}"
        path = write_registry(self.repo / "config/models.conf")
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        _ = write_registry(path, {"roles": {key: "claude:opus:high"}}, update=True)
        _ = self.git("commit", "-qam", "Add the worker profile")
        _ = self.git("push", "-q", "origin", "main")
        peer = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", original)
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}

        def advance_head(_repo: Path, _branch: str) -> str:
            _ = self.git("merge", "--ff-only", peer)
            return peer

        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "is_owner", return_value=False),
              main_push_lock.merge_lock(self.repo, "prune-test"),
              patch.object(models_registry, "_fetch", side_effect=advance_head)):
            models_registry.remove_retired_models(None, frozenset({worker}),
                                                       pilot_reserved=lambda _key, _value, _record: False)
        self.assertNotIn(key, models_registry.parse_registry(path.read_text())["roles"])

    def test_prune_retries_each_new_main_commit_until_main_stops_moving(self) -> None:
        key = "unit.parent/desk.model"
        record = staff.StaffSnapshot((), retired_test_model_keys=frozenset({key}))
        path = write_registry(self.repo / "config/models.conf", {"roles": {"unit.parent/desk": "claude:opus:high"}})
        self.seed()
        commits = [self.git("rev-parse", "HEAD").stdout.strip()]
        for index in range(4):
            _ = self.git("commit", "--allow-empty", "-qm", f"Advance main {index}")
            commits.append(self.git("rev-parse", "HEAD").stdout.strip())
        _ = self.git("reset", "--hard", commits[0])
        checked: list[str] = []

        def advance_main(_address: registry_rows.RoleKey, _value: str, _record: staff.StaffSnapshot) -> bool:
            checked.append(self.git("rev-parse", "HEAD").stdout.strip())
            if len(checked) < len(commits):
                _ = self.git("push", "-q", "origin", f"{commits[len(checked)]}:refs/heads/main")
            return False

        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=False)):
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=advance_main)
        self.assertEqual(checked, commits)
        shared = self.git("--git-dir", str(self.remote), "show", "main:config/models.conf").stdout
        self.assertNotIn(("roles", key), registry_rows.role_values(shared))

    def test_prune_rechecks_reservations_after_a_fast_forward(self) -> None:
        key = "unit.parent/desk.model"
        value = "claude:opus:high"
        record = staff.StaffSnapshot((), retired_test_model_keys=frozenset({key}))
        path = write_registry(self.repo / "config/models.conf", {"roles": {key.removesuffix(".model"): value}})
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        _ = write_registry(path, {"roles": {"showrunner": "claude:sonnet:high"}}, update=True)
        _ = self.git("commit", "-qam", "Change the showrunner default")
        _ = self.git("push", "-q", "origin", "main")
        peer = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", original)
        checked: list[str] = []

        def reserve(address: registry_rows.RoleKey, saved: str, authority: staff.StaffSnapshot) -> bool:
            self.assertEqual((address.encoded(), saved, authority), (key, value, record))
            checked.append(self.git("rev-parse", "HEAD").stdout.strip())
            return False

        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with (patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=True),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(staff, "clear_retired_test_model_keys") as clear):
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=reserve)
        shared = self.git("--git-dir", str(self.remote), "show", "main:config/models.conf").stdout
        roles = registry_rows.role_values(shared)
        self.assertNotIn(("roles", key), roles)
        self.assertEqual(roles["roles", "showrunner.model"], "claude:sonnet:high")
        self.assertEqual(checked, [original, peer])
        clear.assert_called_once_with(frozenset({key}))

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
            'roles': {'unit': 'claude:opus:high', 'showrunner': 'claude:opus:high'},
        })
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        _ = write_registry(path, {'roles': {'showrunner': 'claude:sonnet:high'}}, update=True)
        _ = self.git("commit", "-qam", "Change the showrunner default")
        peer = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.git("reset", "--hard", original)
        local = path.read_text()
        draft = registry_text({'roles': {'designer': 'codex:gpt-test:medium'}}, base_text=local)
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
            key = owner.key.removesuffix(".model")
            self.assertEqual(registry_rows.changes(prior, shared),
                             [registry_rows.RowChange("roles", key, f"{key}={pilot.value()}")])
            self.assertEqual(registry_rows.values(path.read_text())["roles", "designer"], "codex:gpt-test:medium")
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

    def test_role_store_changes_the_program_of_a_live_member_but_not_of_a_worker(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {"roles": {
            "unit": "claude:opus:high", "producer": "claude:opus:high",
            "showrunner": "claude:opus:high", "worker": "codex:gpt-test:high, claude:opus:high"}})
        self.seed()
        before = path.read_bytes()
        environment = {**self.environment, "CONF_DIR": str(path.parent), "MODELS_CONFIG_PUBLISH": "0"}
        producer_id = staff.StaffId("i1716-registry-5-producer")
        showrunner_id = staff.StaffId("i1716-registry-5-showrunner")
        worker_id = staff.StaffId("i1716-registry-5-worker")
        unit_id = staff.StaffId("i1716-registry-5-unit")
        record = staff.StaffSnapshot((
            staff.StaffRow(producer_id, "producer", "i1716-live-producer", staff.StaffRoot(),
                           current_session=producer_id),
            staff.StaffRow(showrunner_id, "showrunner", "fixture-i1716-showrunner", staff.StaffRoot(),
                           current_session=showrunner_id),
            staff.StaffRow(unit_id, "unit", "live-registry-unit", staff.ReportsTo(showrunner_id), current_session=unit_id),
            staff.StaffRow(worker_id, "worker", "fixture-i1716-worker", staff.ReportsTo(showrunner_id),
                           current_session=worker_id, role=staff.KnownWorkerRole("impl"),
                           home=staff.SessionHome(self.root / ".claude2")),
        ))
        for folder, family in ((".claude", "claude"), (".codex", "codex"), (".codex3", "codex"),
                               (".claude0", "assigned"), ("other", "assigned")):
            with self.subTest(folder=folder):
                member = replace(record.rows[-1], home=staff.SessionHome(self.root / folder))
                self.assertEqual(models_registry.member_family(member), family)
        for key, role in (("unit.fixture-i1716-unit.model", "unit"),
                          ("unit.i1716-test-parent/fixture-i1716-unit.model", "unit"),
                          ("unit.fixture-i1716-showrunner/live-registry-unit.model", "live unit"),
                          ("producer.i1716-live-producer.model", "producer"),
                          ("showrunner.fixture-i1716-showrunner.model", "showrunner"),
                          (f"worker.{worker_id}.model", "worker")):
            with self.subTest(key=key), patch.object(staff, "initial_snapshot", return_value=record):
                result = invoke_cli(models_registry, models_registry.main,
                                    ["role-store", "--task", key, "--value", "codex:gpt-test:high"],
                                    environment, self.repo)
                if role in ("producer", "showrunner", "live unit"):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"\n{key.removesuffix('.model')}=codex:gpt-test:high", path.read_text())
                    _ = path.write_bytes(before)
                    continue
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no unique unit" if role == "unit" else "must stay in the claude family", result.stderr)
                self.assertEqual(path.read_bytes(), before)

    def test_role_store_accepts_a_test_unit_without_a_reserved_name(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {"roles": {"unit": "claude:opus:high"}})
        self.seed()
        environment = {**self.environment, "CONF_DIR": str(path.parent), "MODELS_CONFIG_PUBLISH": "0"}
        parent = staff.StaffRow(staff.StaffId("parent"), "test_showrunner", "test-parent", staff.StaffRoot(),
                                current_session=staff.StaffId("parent"))
        row = staff.StaffRow(staff.StaffId("unit"), "test_unit", "test-unit", staff.ReportsTo(parent.id),
                             current_session=staff.StaffId("unit"), unit_type=staff.UnitDetails("direct"))
        key = f"unit.{parent.name}/{row.name}.model"
        with (staff.supplied_snapshot(staff.StaffSnapshot((parent, row))),
              patch.object(staff, "pending_profile_owner", return_value=()),
              patch.object(staff, "is_owner", return_value=True)):
            result = invoke_cli(models_registry, models_registry.main,
                                ["role-store", "--task", key, "--value", "codex:gpt-test:high"],
                                environment, self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        owner = models_registry.resolve_profile_owner("unit", row.id, staff.StaffSnapshot((parent, row)))
        rows = registry_rows.role_values(path.read_text())
        self.assertEqual(rows[("roles", owner.key)], "codex:gpt-test:high, claude:opus:high")
        self.assertNotIn(("roles", key), rows)

    def test_role_store_saves_profiles_with_local_or_deferred_publication(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {'roles': {'designer': 'codex:gpt-test:medium'}})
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
                self.assertEqual(models_registry.parse_registry(path.read_text())["roles"][key.removesuffix(".model")],
                                 value)
                self.assertEqual(self.git("rev-parse", "origin/main").stdout, initial_tip)

    def test_profile_edit_preserves_a_changed_remote_fallback(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {'roles': {'designer': 'codex:gpt-test:high'}})
        self.seed()
        original = self.git("rev-parse", "HEAD").stdout.strip()
        owner = models_registry.resolve_profile_owner("designer", "i1716-registry-1-layout", staff.StaffSnapshot(()))
        replacement = models_registry.role_profile("claude", "opus", "high")
        environment = {**self.environment, "CONF_DIR": str(path.parent), "XDG_STATE_HOME": str(self.root / "state"),
                       "MODELS_CONFIG_PUBLISH": "1", "MODELS_CONFIG_TIER_ONLY": "1"}
        with patch.dict(os.environ, environment, clear=True), patch.object(models_registry, "DEFAULT_PATH", path):
            snapshot = models_registry.preview_snapshot()
            edit = models_registry.prepare_profile_edit("designer", owner, "", snapshot, replacement)
            _ = write_registry(path, {'roles': {'designer': 'codex:gpt-test:medium'}}, update=True)
            _ = self.git("commit", "-qam", "change the designer default")
            _ = self.git("push", "-q", "origin", "main")
            _ = self.git("reset", "--hard", original)
            with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
                _ = models_registry.apply_profile_edit(edit, owner)
            self.assertNotIn(owner.key.removesuffix(".model") + "=", path.read_text())
            current = models_registry.preview_snapshot()
            edit = models_registry.prepare_profile_edit("designer", owner, "", current, replacement)
            saved = models_registry.apply_profile_edit(edit, owner)
            self.assertEqual(saved.publication, models_registry.RegistryPublication.SHARED)
            remote = self.git("show", "origin/main:config/models.conf").stdout
            roles = models_registry.parse_registry(remote)["roles"]
            self.assertEqual(roles[owner.key.removesuffix(".model")],
                             f"{replacement.value()}, codex:gpt-test:medium")
            self.assertEqual(roles["designer"], "codex:gpt-test:medium")

    def test_same_profile_edit_confirms_a_push_after_local_reconciliation_fails(self) -> None:
        path = write_registry(self.repo / "config/models.conf", {'roles': {'designer': 'codex:gpt-test:high'}})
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
            self.assertEqual(models_registry.parse_registry(remote_text)["roles"][owner.key.removesuffix(".model")],
                             f"{replacement.value()}, codex:gpt-test:high")
            merge_head.unlink()
            hook.unlink()
            retry = models_registry.apply_profile_edit(edit, owner)
            self.assertEqual(retry.publication, models_registry.RegistryPublication.SHARED)
            self.assertEqual(retry.text, remote_text)
            self.assertEqual(self.git("rev-parse", "HEAD", "origin/main").stdout.splitlines(), [remote, remote])
            _ = write_registry(path, {"roles": {owner.key.removesuffix(".model"): "claude:sonnet:high"}}, update=True)
            _ = self.git("commit", "-qam", "change the published designer profile")
            _ = self.git("push", "-q", "origin", "main")
            with self.assertRaisesRegex(ValueError, "configuration.*changed after preview"):
                _ = models_registry.apply_profile_edit(edit, owner)

    def test_preview_uses_the_published_pair_during_a_partial_move(self) -> None:
        model_file = write_registry(self.repo / "config/models.conf", {
        })
        cli = self.write(model_file.with_name("cli.conf"), "merge_branch.family=codex\nmerge_branch.codex.model=gpt-test:medium\n")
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
        _ = write_registry(model_file, {"roles": {"worker": "claude:opus:high"}}, update=True)
        _ = self.write(cli, "merge_branch.family=claude\nmerge_branch.claude.model=opus:high\n")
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
        self.assertEqual(cli.read_text(), "merge_branch.family=claude\nmerge_branch.claude.model=opus:high\n")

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
                if environment is not None and environment["GIT_INDEX_FILE"].endswith("/waiting-rows.index"):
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
    def test_dec8_form_is_refused_by_the_approved_reader(self) -> None:
        models = "[roles]\nunit.model=claude:opus:high\nworker.implement.model=codex:gpt-test:high\n"
        with self.assertRaisesRegex(registry_rows.ObsoleteRoleSection, r"obsolete section"):
            _ = registry_rows.configuration_rows(models)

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
            ("empty producers before another section", edit, "", "[roles]\nshowrunner=claude:opus:high\n", "\n"),
        ):
            with self.subTest(case=case):
                prefix = f"[{change.section}]\n{keys}"
                self.assertEqual(registry_rows.replay(prefix + tail, [change], False),
                                 f"{prefix}{change.replacement}\n{added_space}{tail}")

        prefix = "[producers]\nmorty=claude:fable:high\n\n[roles]\nshowrunner=claude:opus:high\n\n[producers]\n"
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
        if (section, key) == ("producer_defaults", "model"):
            return models_registry.producer_launch_settings()
        return models_registry.launch_settings(section, key)

    def test_named_producer_profile_and_fence_use_the_stored_kind(self) -> None:
        live_id, test_id = staff.StaffId("live"), staff.StaffId("test")
        live = staff.StaffRow(live_id, "producer", "i1716-live-producer", staff.StaffRoot(), current_session=live_id)
        test = staff.StaffRow(test_id, "test_producer", "test-producer", staff.StaffRoot(), current_session=test_id)
        _ = write_registry(self.path, {"roles": {f"producer.{row.name}": "claude:sonnet:high" for row in (live, test)},
            "claude.agents": {"opus": "high", "sonnet": "high"}})
        with (staff.supplied_snapshot(staff.StaffSnapshot((live, test))),
              patch.object(staff, "pending_profile_owner", return_value=()) as pending):
            configuration = models_registry.launch_snapshot()
            self.assertTrue(models_registry.producer_profile_is_bound(live.name, configuration))
            self.assertTrue(models_registry.producer_profile_is_bound(test.name, configuration))
            self.assertEqual(models_registry.producer_launch_settings(name=live.name, configuration=configuration).model, "sonnet")
            pending.assert_not_called()
            self.assertEqual(models_registry.producer_launch_settings(name=test.name, configuration=configuration).model, "sonnet")
            pending.assert_called_once_with((f"producer.{test.name}.model",), staff.StaffId(""), "",
                                            operation="", test_destination_only=False)

    def test_missing_message_reviewer_has_no_configured_profile(self) -> None:
        _ = write_registry(self.path)
        self.assertEqual(self.settings("production", "director"), ("claude", "opus", "xhigh", ""))
        with self.assertRaisesRegex(ValueError, "message_review.reviewer: no configured assigned model"):
            _ = self.settings("message_review", "reviewer")


    def test_message_reviewer_uses_approved_claude_selection(self) -> None:
        fallback = ("opus", "medium")
        cases = (
            ("", fallback),
            ("claude:sonnet:high", ("sonnet", "high")),
            ("codex:gpt-test:high, claude:sonnet:high", ("sonnet", "high")),
            ("codex:gpt-test:high", fallback),
            ("claude:sonnet:", ("sonnet", "")),
            ("claude:sonnet:bad", fallback),
        )

        def run(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(argv, timeout=timeout, env=env, capture_output=True, text=True)

        environment = {**os.environ, "MODELS_CONFIG_FILE": str(self.path)}
        for profile, expected in cases:
            with self.subTest(profile=profile):
                _ = write_registry(self.path, {"roles": {"message_review.reviewer": profile or None}})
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

    def test_obsolete_role_sections_and_keys_refuse_without_writes(self) -> None:
        valid = "[roles]\nworker=claude:opus:high\n\n[claude.agents]\nopus=high\n"
        agents = Path(__file__).resolve().parents[1] / "agents"
        commands = (
            ["bash", "-c", 'source "$1"; agents_resolve direct.impl', "resolver", str(agents / "models_config.sh")],
            ["bash", str(agents / "default_models.sh"), "worker"],
        )
        _ = (self.root / "cli.conf").write_text("interactive.family=claude\n")
        cases = [(section, f"[{section}]\n") for section in (
            "assignments", "production", "production.claude", "direct", "direct.codex", "direct.options",
            "director", "design_roles", "design_roles.codex", "producer_defaults", "role_service_tiers",
        )]
        cases.extend(("roles", f"[roles]\n{row}\n") for row in (
            "producer.model=claude:opus:high", "worker.service_tier=flex", "unit.east.compact_window=300000",
        ))
        for approved in ("", valid):
            for section, obsolete in cases:
                with self.subTest(section=section, mixed=bool(approved)):
                    _ = self.path.write_text(approved + obsolete)
                    before = {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}
                    message = f"models.conf: obsolete section [{section}]. Use [roles]"
                    with self.subTest(reader="Python"), self.assertRaisesRegex(ValueError, re.escape(message)):
                        _ = models_registry.preview_snapshot()
                    shell_case = section in ("direct", "roles")
                    if not shell_case:
                        with self.subTest(reader="parser"):
                            with self.assertRaises(registry_rows.ObsoleteRoleSection) as error:
                                _ = registry_rows.configuration_rows(approved + obsolete)
                            self.assertEqual(str(error.exception), message)
                    for command in (commands if shell_case else ()):
                        with self.subTest(reader=command[1]):
                            result = subprocess.run(command, capture_output=True, text=True,
                                                    timeout=TEST_HANG_GUARD_SECS)
                            self.assertNotEqual(result.returncode, 0, result.stdout)
                            self.assertIn(message, result.stderr)
                    self.assertEqual({path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}, before)
        _ = self.path.write_text(valid)
        self.assertEqual(self.settings("direct", "impl").model, "opus")
        for command in commands:
            result = subprocess.run(command, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_obsolete_role_option_sections_refuse_in_old_and_mixed_files(self) -> None:
        for section in ("production.options", "director.options", "producer_defaults.options"):
            for approved in ("", "[roles]\nunit=claude:opus:high\n"):
                with self.subTest(section=section, mixed=bool(approved)):
                    _ = self.path.write_text(f"{approved}[{section}]\nclaude_account=workers\n")
                    message = re.escape(f"models.conf: obsolete section [{section}]. Use [roles]")
                    with self.assertRaisesRegex(registry_rows.ObsoleteRoleSection, message):
                        _ = models_registry.preview_snapshot()

    def test_model_row_refusal_preserves_approved_named_profiles(self) -> None:
        profile = "[roles]\ndesigner.model=claude:opus:high\n"
        message = re.escape("models.conf: obsolete section [roles]. Use [roles]")
        for obsolete in (profile, "[roles]\ndesigner.model.model=claude:opus:high\n",
                         "[roles]\ndesigner=claude:opus:medium\nproducer.model=claude:opus:high\n"):
            with self.subTest(obsolete=obsolete), self.assertRaisesRegex(registry_rows.ObsoleteRoleSection, message):
                _ = self.path.write_text(obsolete)
                _ = models_registry.preview_snapshot()
        for approved in ("designer=claude:opus:medium\n", "[service_tiers]\n"):
            with self.subTest(approved=approved):
                _ = self.path.write_text(profile + approved + "[claude.agents]\nopus=high\n")
                selected = models_registry.resolve_profile("designer", "model", "", "", "", models_registry.preview_snapshot())
                self.assertEqual(selected.key, "designer.model.model")
                self.assertEqual(selected.settings, models_registry.LaunchSettings("claude", "opus", "high", ""))

    def test_obsolete_registry_refuses_before_catalog_sync_creates_state(self) -> None:
        _ = self.path.write_text("[assignments]\ndirect=codex\n")
        before = self.path.read_bytes()
        state = self.root / "sync-state" / "last_success"
        environment = {**os.environ, "MODELS_CONFIG_TIER_ONLY": "0", "MODELS_LAUNCH_CONFIGURATION": "",
                       "MODELS_CONFIG_FILE": str(self.path), "CODEX_CATALOG_SYNC_STATE_FILE": str(state)}
        with self.assertRaisesRegex(registry_rows.ObsoleteRoleSection, r"obsolete section \[assignments\]"):
            _ = models_registry.launch_configuration(environment)
        self.assertFalse(state.parent.exists())
        self.assertEqual(self.path.read_bytes(), before)

    def test_named_tier_applies_when_a_forced_family_uses_the_worker_kind_model(self) -> None:
        _ = write_registry(self.path, {
            'service_tiers': {'worker.staff-one': 'fast', 'worker.test': 'flex'},
            'codex.agents': {'gpt-test': 'high'},
            'roles': {'worker': 'claude:opus:high', 'worker.test': 'codex:gpt-test:high', 'worker.staff-one': 'claude:opus:low'},
        }, base_text="[test_fixture]\n")
        launch = models_registry.resolve_profile("worker", "", "", "staff-one", "test",
            models_registry.launch_snapshot(), requested_family="codex")
        self.assertEqual((launch.settings.model, launch.settings.service_tier), ("gpt-test", "fast"))
        self.assertEqual(self.forced_worker_shell_settings(), launch.settings)

    def test_forced_worker_family_can_use_the_shared_model_after_two_other_family_rows(self) -> None:
        _ = write_registry(self.path, {
            'service_tiers': {'worker.staff-one': 'fast', 'worker.test': 'flex'},
            'claude.agents': {'opus': 'low,medium'},
            'codex.agents': {'gpt-test': 'high'},
            'roles': {'worker': 'codex:gpt-test:high', 'worker.test': 'claude:opus:medium', 'worker.staff-one': 'claude:opus:low'},
        },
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
        _ = write_registry(self.path, {
            'compact_windows': {'unit': '280000', 'unit.duplicate': '320000'},
            'claude.agents': {'opus': 'high', 'sonnet': 'high'},
            'roles': {'unit': 'claude:opus:high', 'unit.duplicate': 'claude:sonnet:high'},
        }, base_text="[test_fixture]\n")
        configuration = models_registry.launch_snapshot()
        self.assertEqual(member_launch.staff_launch_settings(member, record, configuration).model, "sonnet")
        self.assertEqual(pane_record.member_compact_window(member.current_session, record, configuration=configuration),
                         ["--autocompact", "320000"])

    def test_approved_window_uses_the_qualified_address_and_accepts_design_roles(self) -> None:
        _ = write_registry(self.path, {
            'compact_windows': {'unit': '280000', 'unit.east/duplicate': '310000', 'designer': '320000', 'design_reviewer': '330000'},
            'roles': {'unit': 'claude:opus:high'},
        }, base_text="[test_fixture]\n")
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

    def test_test_unit_window_does_not_use_the_production_namesake(self) -> None:
        east, west, live, test = self.namesake_units("desk").rows
        west = replace(west, kind="test_showrunner", name="east")
        east = replace(east, name="east")
        test = replace(test, kind="test_unit")
        record = staff.StaffSnapshot((east, west, live, test))
        _ = write_registry(self.path, {"compact_windows": {"unit": "280000", "unit.east/desk": "320000"}})
        configuration = models_registry.launch_snapshot()
        for member, window in ((live, "320000"), (test, "280000")):
            with self.subTest(kind=member.kind):
                self.assertEqual(models_registry.compact_window_arguments("unit", configuration=configuration,
                                 member=member, record=record), ["--autocompact", window])

    def test_window_write_reports_the_invalid_role_before_parsing_its_name(self) -> None:
        text = "[roles]\nworker=claude:opus:high\n\n[compact_windows]\nunit.%ZZ=320000\n"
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

    def test_invalid_unrelated_profile_does_not_block_a_worker(self) -> None:
        _ = write_registry(self.path, {
            'claude.agents': {'opus': 'high'},
            'roles': {'worker': 'claude:opus:high', 'designer': 'invalid'},
        }, base_text="[test_fixture]\n")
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
                _ = write_registry(self.path, {
                    'producers': {'morty': 'claude:sonnet:max'},
                    'roles': {'producer': value},
                })
                if valid:
                    assert isinstance(value, str)
                    settings = models_registry.producer_launch_settings()
                    self.assertEqual(f"{settings.kind}:{settings.model}:{settings.effort}", value)
                else:
                    with self.assertRaises(ValueError):
                        _ = models_registry.producer_launch_settings()

    def test_cli_model_uses_the_worker_catalog_in_python_and_bash(self) -> None:
        from scripts.lint.memory_test_support import write_config_fixture

        _ = write_registry(self.path, {'claude.agents': ExactRows({'sonnet': 'high'})})
        pinned = write_registry(self.root / "worker.conf", {'claude.agents': ExactRows({'opus': 'high'})})
        _ = write_config_fixture(self.root / "cli.conf", "merge_branch.family=claude\nmerge_branch.claude.model=opus:high")
        with patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(pinned)}):
            expected = ("claude", "opus", "high", "")
            self.assertEqual(models_registry.launch_settings("cli", "merge_branch"), expected)
            self.assertEqual(self.shell_settings("cli", "merge_branch"), expected)

    def test_cli_launch_keeps_the_model_file_and_cli_choices_from_one_snapshot(self) -> None:
        _ = write_registry(self.path)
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

    def test_shared_showrunner_name_selects_the_live_owner(self) -> None:
        _ = self.enterContext(patch.object(staff, "pending_profile_owner", return_value=()))
        east, west = self.namesake_units("desk").rows[:2]
        test = replace(west, kind="test_showrunner", name=east.name)
        record = staff.StaffSnapshot((test, east))
        live_owner = models_registry.resolve_profile_owner("showrunner", east.name, record)
        test_owner = models_registry.resolve_profile_owner("showrunner", test.id, record)
        assert isinstance(live_owner, models_registry.EnrolledProfileOwner)
        assert isinstance(test_owner, models_registry.EnrolledProfileOwner)
        self.assertEqual((live_owner.staff_id, test_owner.staff_id), (east.id, test.id))
        self.assertNotEqual(live_owner.key, test_owner.key)

    def test_prune_refuses_a_second_save_without_a_new_commit(self) -> None:
        key = "unit.parent/desk.model"
        value = "claude:opus:high"
        record = staff.StaffSnapshot((), retired_test_model_keys=frozenset({key}))
        registry = write_registry(self.path, {"roles": {key.removesuffix(".model"): value}})
        before = registry.read_text()

        def replace_registry(_address: registry_rows.RoleKey, _value: str, _record: staff.StaffSnapshot) -> bool:
            write_text_atomic(registry, before)
            return False

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as save,
              self.assertRaisesRegex(OSError, "agents prune-test-state")):
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=replace_registry)
        save.assert_called_once()
        self.assertEqual(registry.read_text(), before)

    def test_prune_keeps_an_identical_pilot_replacement(self) -> None:
        key = "unit.parent/desk.model"
        value = "claude:opus:high"
        record = staff.StaffSnapshot((), retired_test_model_keys=frozenset({key}))
        registry = write_registry(self.path, {"roles": {key.removesuffix(".model"): value}})
        before = registry.read_text()
        checks = 0

        def reserve(address: registry_rows.RoleKey, saved: str, authority: staff.StaffSnapshot) -> bool:
            nonlocal checks
            checks += 1
            self.assertEqual((address.encoded(), saved, authority), (key, value, record))
            if checks > 1:
                return True
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=lambda _address, _value, _record: False)
            self.assertNotIn(("roles", key), registry_rows.role_values(registry.read_text()))
            write_text_atomic(registry, before)
            return False

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=False)):
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=reserve)
        self.assertEqual(checks, 2)
        self.assertEqual(registry.read_text(), before)

    def test_selected_retirement_removes_only_unshared_live_profiles(self) -> None:
        parent, other, unit, active = self.namesake_units("desk").rows
        worker = staff.StaffRow(staff.StaffId("seat-id"), "worker", "seat", staff.ReportsTo(unit.id),
                                current_session=staff.StaffId("seat-session"), role=staff.KnownWorkerRole("impl"))
        record = staff.StaffSnapshot((parent, other, active))
        removed = {f"unit.{registry_rows.encode_component(parent.name)}/desk", "worker.seat-id"}
        kept = {"unit", "unit.desk", "worker", "worker.implement", "designer.seat", "reviewer.seat",
                f"unit.{registry_rows.encode_component(other.name)}/desk"}
        registry = write_registry(self.path, {"roles": dict.fromkeys(kept | removed, "claude:opus:high")})
        kept.update(set(models_registry.parse_registry(registry.read_text())["roles"]) - removed)
        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(staff, "authority_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=False)):
            for selected, expected in ((None, kept | removed), ((worker, unit), kept)):
                models_registry.remove_retired_models(selected, frozenset(), pilot_reserved=lambda _key, _value, _record: False)
                self.assertEqual(set(models_registry.parse_registry(registry.read_text())["roles"]), expected)

    def test_retirement_retry_keeps_an_identical_pilot_replacement(self) -> None:
        parent, _, unit, _ = self.namesake_units("desk").rows
        parent = replace(parent, name="parent")
        retired = replace(unit, kind="test_unit")
        key = "unit.parent/desk.model"
        value = "claude:opus:high"
        record = staff.StaffSnapshot((parent,), retired_test_model_keys=frozenset({key}))
        registry = write_registry(self.path, {"roles": {key.removesuffix(".model"): value}})
        before = registry.read_text()
        replaced = False

        def snapshot() -> staff.StaffSnapshot:
            nonlocal replaced
            if not replaced:
                replaced = True
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=lambda _address, _value, _record: False)
                self.assertNotIn(("roles", key), registry_rows.role_values(registry.read_text()))
                write_text_atomic(registry, before)
            return record

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(staff, "authority_snapshot", side_effect=snapshot),
              patch.object(staff, "is_owner", return_value=False)):
            models_registry.remove_retired_models((retired,), frozenset(), pilot_reserved=lambda _address, _value, _record: True)
        self.assertEqual(registry.read_text(), before)

    def test_conditional_unit_edit_keeps_namesake_profiles_separate(self) -> None:
        name = "long.name #1=on % café"
        bare = f"unit.{registry_rows.encode_component(name)}"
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
        _ = self.enterContext(patch.object(staff, "pending_profile_owner", return_value=()))
        record = self.namesake_units("duplicate")
        live_parent, test_parent, live, test = record.rows
        test_parent = replace(test_parent, kind="test_showrunner", name=live_parent.name)
        test = replace(test, kind="test_unit")
        record = staff.StaffSnapshot((live_parent, test_parent, live, test))
        bare = "unit.duplicate.model"
        qualified = "unit.east%231/duplicate.model"
        _ = write_registry(self.path, {"roles": {"unit": "claude:opus:high",
                                                bare.removesuffix(".model"): "claude:opus:medium",
                                                qualified.removesuffix(".model"): "claude:sonnet:high"}})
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
        self.assertEqual(values["roles", test_owner.key], "codex:gpt-test:high, claude:opus:high")
        self.assertEqual(self.unit_profile(live_owner).triple, live_profile.triple)
        renamed = replace(test, name="renamed-test")
        renamed_owner = models_registry.resolve_profile_owner("unit", test.id, replace(record, rows=(*record.rows[:3], renamed)))
        self.assertEqual(renamed_owner.key, test_owner.key)
        self.assertEqual(self.unit_profile(renamed_owner).triple, profile)

    def test_test_unit_pilot_does_not_rekey_a_live_namesake(self) -> None:
        _ = self.enterContext(patch.object(staff, "pending_profile_owner", return_value=()))
        name = "i1716-registry-7-test-pilot"
        record = self.namesake_units(name, phase=7)
        live_parent, test_parent, live, test = record.rows
        live_parent = replace(live_parent, kind="showrunner")
        live = replace(live, kind="unit")
        before_enrollment = staff.StaffSnapshot((live_parent, test_parent, live))
        record = replace(before_enrollment, rows=(*before_enrollment.rows, test))
        bare = f"unit.{name}.model"
        _ = write_registry(self.path, {"roles": {bare.removesuffix(".model"): "claude:sonnet:high"}})
        owner = models_registry.prospective_unit_owner(name, test_parent.id, "pilot-intent", before_enrollment)
        profile = models_registry.parse_role_profile("codex:gpt-test:high")
        edit = models_registry.prepare_pilot_profile_edit(owner, models_registry.preview_snapshot(), profile)
        saved = models_registry.apply_profile_edit(edit, owner)
        self.assertEqual(registry_rows.role_values(saved.text)["roles", bare], "claude:sonnet:high")
        test_owner = models_registry.resolve_profile_owner("unit", test.id, record)
        self.assertEqual(self.unit_profile(test_owner).triple, profile)

    def test_snapshot_refuses_a_malformed_role_key_in_an_incomplete_registry(self) -> None:
        for key in ("unit%2Epilot", "unit.east.west"):
            with self.subTest(key=key):
                _ = write_registry(self.path, {"roles": ExactRows({key: "claude:opus:high"})})
                with self.assertRaisesRegex(ValueError, rf"invalid role key '{re.escape(key)}\.model'"):
                    _ = models_registry.preview_snapshot()

    def test_recorded_role_names_keep_settings_names_and_unknown_tasks(self) -> None:
        for expected, names in (
            ("worker.implement", ("impl", "implement", "worker.impl", "direct.impl", "direct.implement",
                                  "delegate.impl", "delegate.implement")),
            ("worker.test", ("test", "direct.test", "delegate.test")),
            ("worker.fix", ("fix", "direct.fix", "delegate.fix")),
            ("worker.review", ("review", "direct.review", "delegate.review")),
            ("designer", ("worker.astra-designer", "direct.astra-designer", "design_roles.designer")),
            ("design_reviewer", ("worker.astra-reviewer", "direct.astra-reviewer", "design_roles.reviewer")),
            ("unit", ("production.director",)),
            ("showrunner", ("production.showrunner",)),
            ("producer", ("producer_defaults.model",)),
            ("worker", ()), ("direct.simplify", ()), ("", ()),
        ):
            for name in (*names, expected):
                with self.subTest(name=name):
                    self.assertEqual(models_registry.recorded_role_name(name), expected)

    def test_role_keys_round_trip_canonical_addresses(self) -> None:
        cases: tuple[tuple[str, registry_rows.RoleKind, tuple[str, ...], registry_rows.RoleSettingName], ...] = (
            ("producer.model", "producer", (), "model"),
            ("showrunner.ops%231%3Don.model", "showrunner", ("ops#1=on",), "model"),
            ("unit.east%2F1/caf%C3%A9%25.service_tier", "unit", ("east/1", "café%"), "service_tier"),
            ("unit.compact_window", "unit", (), "compact_window"),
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
        _ = write_registry(self.path, {
            'roles': ExactRows({'unit': 'claude:opus:high', 'unit.east%231/duplicate': 'codex:gpt-test:medium'}),
            'service_tiers': {'unit': 'flex', 'unit.east%231/duplicate': 'fast'},
            'compact_windows': {'unit': '283800'},
        })
        snapshot = models_registry.preview_snapshot()
        cases: tuple[tuple[registry_rows.RoleSettingName, str, str], ...] = (
            ("model", "codex:gpt-test:medium", "claude:opus:high"),
            ("service_tier", "fast", "flex"),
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
        _ = write_registry(self.path, {'roles': {'unit.duplicate': 'claude:sonnet:high'}})
        intent = "i1716-registry-1-launch-west"
        owner = models_registry.prospective_unit_owner(name, records.rows[1].id, intent, before_enrollment)
        snapshot = models_registry.preview_snapshot()
        profile = models_registry.role_profile("codex", "gpt-test", "high")
        edit = models_registry.prepare_profile_edit("unit", owner, "", snapshot, profile)
        _ = write_registry(self.path, {'roles': {'unit': 'claude:opus:high'}}, update=True)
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
        bare = f"unit.{name}"
        _ = write_registry(self.path, {"roles": {"unit": "claude:opus:high", bare: "codex:gpt-test:"},
                                       "service_tiers": {bare: "flex"}})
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
        self.assertNotIn(bare, models_registry.parse_registry(saved.text)["service_tiers"])
        east = models_registry.resolve_profile_owner("unit", records.rows[2].id, records)
        west = models_registry.resolve_profile_owner("unit", records.rows[3].id, records)
        self.assertEqual(self.unit_profile(east).settings, ("codex", "gpt-test", "", "flex"))
        self.assertIsInstance(self.unit_profile(east).triple.effort, models_registry.NativeDefaultEffort)
        self.assertEqual(self.unit_profile(west).settings, ("claude", "opus", "high", ""))
        self.assertEqual(self.unit_profile(west).key, "unit.model")

    def test_launch_settings_match_shell_role_resolution_and_tier_precedence(self) -> None:
        for family in ("codex", "claude"):
            profile = "codex:gpt-test:medium" if family == "codex" else "claude:sonnet:max"
            for section, task, role in (
                ("direct", "impl", "worker.implement"),
                ("direct", "review", "worker.review"),
                ("design_roles", "designer", "designer"),
                ("producer_defaults", "model", "producer"),
            ):
                tiers_to_test = ("", "fast", "flex", "default") if task in ("impl", "designer") else ("", "fast")
                for tier in tiers_to_test:
                    with self.subTest(family=family, role=role, tier=tier):
                        tiers = {"worker": "flex"} if section == "direct" else {}
                        tiers[role] = tier or ("flex" if section != "direct" else "")
                        _ = write_registry(self.path, {"roles": {role: profile}, "service_tiers": tiers})
                        self.assertEqual(tuple(self.settings(section, task)), self.shell_settings(section, task))

    def test_resolver_shares_only_identical_inputs_for_one_scope(self) -> None:
        from scripts.lib import models_registry

        calls = self.root / "calls"
        startup = self.root / "startup"
        _ = startup.write_text('if [[ $0 == launch-settings ]]; then echo run >> "$CONF_DIR/calls"; fi\n')
        _ = write_registry(self.path, {"roles": {"worker.implement": "codex:gpt-test:high",
                                                 "worker.review": "claude:opus:high"}})
        with patch.dict(os.environ, {"BASH_ENV": str(startup), "MODELS_CONFIG_FILE": str(self.path)}):
            with models_registry.share_resolver_results():
                first = self.settings("direct", "impl")
                self.assertEqual(self.settings("direct", "impl"), first)
                self.assertEqual(calls.read_text().splitlines(), ["run"])
                self.assertNotEqual(self.settings("direct", "review"), first)
                self.assertEqual(len(calls.read_text().splitlines()), 2)
                for _attempt in range(2):
                    with self.assertRaises(ValueError):
                        models_registry.check_agent_value(self.path, "test", "codex", "unknown:bad")
                self.assertEqual(len(calls.read_text().splitlines()), 3)
            self.assertEqual(self.settings("direct", "impl"), first)
            _ = write_registry(self.path, {"roles": {"worker.implement": "claude:sonnet:max"}})
            self.assertEqual(self.settings("direct", "impl").model, "sonnet")
            self.assertEqual(len(calls.read_text().splitlines()), 5)

    def test_registry_changes_affect_the_next_launch(self) -> None:
        from scripts.lib import models_registry

        _ = write_registry(self.path, {
            'roles': {'worker.implement': 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'codex:gpt-test:high, claude:opus:xhigh'},
        })
        first = models_registry.launch_settings("direct", "impl")
        _ = write_registry(self.path, {
            'roles': {'worker.implement': 'claude:sonnet:max, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        second = models_registry.launch_settings("direct", "impl")
        self.assertNotEqual((first.kind, first.model), (second.kind, second.model))
        self.assertEqual((second.kind, second.model, second.effort, second.service_tier),
                         self.shell_settings("direct", "impl"))

        configuration = models_registry.launch_configuration(os.environ)
        _ = write_registry(self.path, {
            'roles': {'worker.implement': 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'codex:gpt-test:high, claude:opus:xhigh'},
        })
        for inherited, expected in ((False, first), (True, second)):
            environment = configuration.environment(os.environ) if inherited else dict(os.environ)
            with self.subTest(inherited=inherited), patch.dict(os.environ, environment):
                self.assertEqual(models_registry.launch_settings("direct", "impl"), expected)

    def test_launch_settings_starts_no_python_registry_process(self) -> None:
        _ = write_registry(self.path, {
            'roles': {'producer': 'claude:fable:max'},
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
             "\n[roles]\nworker.implement=codex:gpt-test:high\n[service_tiers]\nworker=flex\n"),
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
            ("direct", "impl", {'roles': {'worker.implement': 'codex:missing-agent:high, claude:opus:high'}}),
            ("direct", "impl", {'roles': {'worker.implement': 'codex:gpt-test:invalid-effort, claude:opus:high'}}),
            ("direct", "impl", {"roles": {"worker.implement": "claude::high"}}),
            ("direct", "impl", {"roles": {"worker.implement": "codex:gpt-test:high, codex:gpt-test:medium"}}),
            ("direct", "impl", {'service_tiers': {'worker': 'unknown-tier'}}),
            ("producer_defaults", "model", {'roles': {'producer': 'codex:missing-agent:high'}}),
            ("producer_defaults", "model", {'roles': {'producer': 'codex:gpt-test:invalid-effort'}}),
            ("producer_defaults", "model", {'roles': {'producer': None}}),
            ("producer_defaults", "model", {'roles': {'producer': 'unknown-family:gpt-test:high'}}),
            ("producer_defaults", "model", {'roles': {'producer': 'codex:gpt-test'}}),
            ("producer_defaults", "model", {'roles': {'producer': 'codex::high'}}),
            ("producer_defaults", "model", {'roles': {'producer': 'codex:gpt-test:high:extra'}}),
        )
        for section, key, rows in cases:
            with self.subTest(section=section, key=key, rows=rows):
                _ = write_registry(self.path, rows)
                with self.assertRaises(ValueError):
                    _ = self.settings(section, key)

    def test_compact_windows_give_only_a_role_with_a_key_its_window(self) -> None:
        _ = write_registry(self.path, {'compact_windows': {'producer': '300000'}})
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(models_registry.compact_window_arguments("producer"), ["--autocompact", "300000"])
            for role in ("unit", "showrunner", "worker"):
                with self.subTest(role=role):
                    self.assertEqual(models_registry.compact_window_arguments(role), [])
        self.assertEqual(errors.getvalue(), "")
        _ = write_registry(self.path)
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
        _ = write_registry(self.path, {"compact_windows": {"unit": "bad"}})
        with self.assertRaisesRegex(ValueError, r"^\[compact_windows\] unit: --autocompact "):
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

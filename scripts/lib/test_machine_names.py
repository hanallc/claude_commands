"""Find machine names in script code; each script reads them from configuration with scripts.lib.machines.

test_source_scans runs the scan over scripts/ in its one pass. This module holds the scan and its own tests.
"""
from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import textwrap
from typing import cast
import unittest
from unittest import mock

from scripts.lib import conf, machines

ROOT = Path(__file__).resolve().parents[2]
SCANNED_SUFFIXES = frozenset({"", ".py", ".sh", ".zsh", ".bash", ".json", ".html", ".js", ".mjs", ".cjs", ".jq",
                              ".toml", ".tmpl", ".plist", ".conf"})
# Test code and test data use a machine name as data.
TEST_PATH = re.compile(r"(^|/)test_|_test_support\.|/tests?/|fixture")
COMMENT_STARTS = ("#", "//", "<!--")
NAME_WAITS_FOR_NATE = "name, waits for nate"
# A saved field or config key name that holds a machine name. Each one keeps its name until nate gives the new one.
ALLOWED_NAMES: Mapping[str, str] = {
    "natedev_forward_seconds": NAME_WAITS_FOR_NATE,
    "natedev_only": NAME_WAITS_FOR_NATE,
    "natedev_won": NAME_WAITS_FOR_NATE,
    "on_natedev": NAME_WAITS_FOR_NATE,
    "copy_natedev_s": NAME_WAITS_FOR_NATE,
    "natedev_record": NAME_WAITS_FOR_NATE,
    "_natedev_hold": NAME_WAITS_FOR_NATE,
    "natedev_and_phone": NAME_WAITS_FOR_NATE,
}
# The files that still name a machine in code, with the owner unit that removes each one (List 846).
# Each fix removes its files; a file with no machine name left must leave this list.
OPEN_FILES: Mapping[str, str] = {
    "scripts/accounts/accounts.py": "linus accounts",
    "scripts/accounts/next_moves.py": "linus accounts",
    "scripts/accounts/role_map.py": "linus accounts",
    "scripts/agents/inventory.py": "linus postmaster",
    "scripts/agents/remote.py": "linus postmaster",
    "scripts/agents/shutdown.py": "linus postmaster",
    "scripts/aws_target/aws_page.py": "aws",
    "scripts/aws_target/aws_prices.html": "aws",
    "scripts/aws_target/aws_target.py": "aws",
    "scripts/aws_target/console_help.py": "aws",
    "scripts/aws_target/gate_box.py": "aws",
    "scripts/aws_target/gpu_size_trial.py": "aws",
    "scripts/aws_target/hana_placement_adapter.py": "aws",
    "scripts/aws_target/plan_identity.py": "aws",
    "scripts/backup/state_backup.py": "resources",
    "scripts/build_hold/build_hold.py": "queue",
    "scripts/build_hold/hold_applies.py": "queue",
    "scripts/build_hold/hold_enforcer.py": "queue",
    "scripts/build_hold/install_cargo_wrapper.sh": "queue",
    "scripts/build_queue/admission_client.py": "queue",
    "scripts/build_queue/admission_records.py": "queue",
    "scripts/build_queue/admission_service.py": "queue",
    "scripts/build_queue/builds_page_real_rows.json": "queue",
    "scripts/build_queue/first_step.py": "queue",
    "scripts/build_queue/head_stall.py": "queue",
    "scripts/build_queue/kill_action.py": "queue",
    "scripts/build_queue/limits_view.py": "queue",
    "scripts/build_queue/memory_feed.py": "queue",
    "scripts/build_queue/memory_live.html": "queue",
    "scripts/build_queue/memory_page_proof.mjs": "queue",
    "scripts/build_queue/placement.py": "queue",
    "scripts/build_queue/snapshot_codec.py": "queue",
    "scripts/build_queue/target_availability.py": "queue",
    "scripts/build_targets/build_targets.py": "queue",
    "scripts/build_targets/gate_targets.py": "queue",
    "scripts/build_targets/mac_linux.py": "queue",
    "scripts/build_targets/targets.py": "queue",
    "scripts/buildlog/aws_report.py": "report",
    "scripts/buildlog/charts.py": "report",
    "scripts/buildlog/cli.py": "report",
    "scripts/buildlog/costs.py": "report",
    "scripts/buildlog/health.py": "report",
    "scripts/buildlog/holds.py": "report",
    "scripts/buildlog/index.py": "report",
    "scripts/buildlog/mac_idle.py": "report",
    "scripts/buildlog/mac_idle_alert.py": "report",
    "scripts/buildlog/mac_outcome.py": "report",
    "scripts/buildlog/mac_report.py": "report",
    "scripts/buildlog/machine_facts.py": "report",
    "scripts/buildlog/machine_watch.py": "report",
    "scripts/buildlog/memory.py": "report",
    "scripts/buildlog/moments.py": "report",
    "scripts/buildlog/record.py": "report",
    "scripts/buildlog/report.py": "report",
    "scripts/buildlog/sync.py": "report",
    "scripts/buildlog/vault_pull.py": "report",
    "scripts/copies/copies.py": "aws",
    "scripts/direct/phase_process.py": "verify",
    "scripts/direct/phase_wait_holder.py": "verify",
    "scripts/direct/step_record.py": "verify",
    "scripts/direct/verify.sh": "verify",
    "scripts/direct/verify_saved.py": "verify",
    "scripts/disks/cleanup_old_folders.py": "resources",
    "scripts/feature_log/feature_log.py": "report",
    "scripts/feature_log/inventory.py": "report",
    "scripts/hana_instances/hana_instances.py": "verify",
    "scripts/hooks/mac_files.py": "sdlc devtools",
    "scripts/hooks/pre-tool-use-brp-launch-gate.sh": "sdlc devtools",
    "scripts/hooks/pre-tool-use-build-hold-guard.py": "queue",
    "scripts/lib/build_steps.py": "verify",
    "scripts/lib/live_settings.py": "verify",
    "scripts/lib/live_state_tests.py": "verify",
    "scripts/lib/main_publish.py": "verify",
    "scripts/lib/zone.py": "verify",
    "scripts/lint/memory_admit.py": "resources",
    "scripts/lint/sweep.py": "resources",
    "scripts/mac_test/audit.py": "verify",
    "scripts/mac_test/copy_watch.py": "verify",
    "scripts/mac_test/floor_claims.py": "verify",
    "scripts/mac_test/mac_gate.py": "verify",
    "scripts/mac_test/mac_test.py": "verify",
    "scripts/mac_test/offload.py": "verify",
    "scripts/message/notifier.sh": "linus postmaster",
    "scripts/message/rca.py": "linus postmaster",
    "scripts/message/send.py": "linus postmaster",
    "scripts/message/send_later.py": "linus postmaster",
    "scripts/monitor/monitor-macos.sh": "report",
    "scripts/monitor/monitor.sh": "report",
    "scripts/notify/auto_silence.py": "linus postmaster",
    "scripts/notify/push_catalog.py": "linus postmaster",
    "scripts/notify/push_texts_reviewed.json": "linus postmaster",
    "scripts/notify/pushover.py": "linus postmaster",
    "scripts/notify/silence.py": "linus postmaster",
    "scripts/production/fake_ssh.py": "aws",
    "scripts/production/gate.py": "aws",
    "scripts/production/gate_rename_deploy/deploy_gate_rename.py": "aws",
    "scripts/production/gate_rename_deploy/move_gate_state.py": "aws",
    "scripts/production/hand_made.py": "aws",
    "scripts/production/hand_made_guest.py": "aws",
    "scripts/production/hand_made_mac.py": "aws",
    "scripts/production/land_runs.py": "sdlc devtools",
    "scripts/production/log_backup.py": "verify",
    "scripts/production/merge_checkpoint.py": "natemerge (List 819)",
    "scripts/production/staff.py": "sdlc devtools",
    "scripts/production/the_list.py": "sdlc devtools",
    "scripts/rebuild/need.py": "report",
    "scripts/review_links/branch_page.py": "sdlc admin-console",
    "scripts/review_links/for_you.py": "sdlc admin-console",
    "scripts/review_links/go_ledger.py": "sdlc admin-console",
    "scripts/review_links/new_item.py": "sdlc admin-console",
    "scripts/review_links/reply_tokens.py": "sdlc admin-console",
    "scripts/review_links/serve.py": "sdlc admin-console",
    "scripts/shot_report/changes.py": "report",
    "scripts/shot_report/shot_report.py": "report",
    "scripts/statusline/rebuild_row.py": "report",
    "scripts/usage/collect.py": "report",
    "scripts/usage/command_use.py": "report",
    "scripts/usage/context_economy.py": "report",
    "scripts/usage/outcomes.py": "report",
    "scripts/usage/usage_report.py": "report",
    "scripts/usage/waste_watch.py": "report",
    "scripts/validate_and_push/validate_ci.sh": "verify",
    "scripts/whoami/hana_runner_token.py": "linus accounts",
    "scripts/whoami/quota_alert.py": "linus accounts",
    "scripts/whoami/token_expiry.py": "linus accounts",
    "scripts/worktree/worktrees.py": "resources",
}


def refused_names() -> tuple[str, ...]:
    """Return the home machine and each workstation host name from the repository configuration."""
    with mock.patch.dict(os.environ, {"CONF_DIR": str(ROOT / "config")}):
        home = machines.home_machine()
        hosts = (host for alias in conf.read("machines").words("aliases") for host in machines.host_names(alias))
        return tuple(dict.fromkeys(name.casefold() for name in (home, *hosts)))


def scans_machine_names(relative: str) -> bool:
    """Select the script files that are not test code or test data."""
    return PurePosixPath(relative).suffix in SCANNED_SUFFIXES and TEST_PATH.search(relative) is None


def may_name_a_machine(source: str, names: Iterable[str]) -> bool:
    folded = source.casefold()
    return any(name in folded for name in names)


def _docstrings(tree: ast.Module) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                found.add(id(first.value))
    return found


def python_places(tree: ast.Module, names: Iterable[str]) -> list[str]:
    """Name each code name and string value that holds a machine name. Comments and docstrings pass."""
    refused = tuple(names)
    docstrings = _docstrings(tree)
    places: list[str] = []
    for node in ast.walk(tree):
        if id(node) in docstrings:
            continue
        line = getattr(node, "lineno", 0)
        fields: list[tuple[str, object]] = list(ast.iter_fields(node))
        for field, value in fields:
            values = cast(list[object], value) if isinstance(value, list) else [value]
            for item in values:
                if not isinstance(item, str) or not may_name_a_machine(item, refused):
                    continue
                if isinstance(node, ast.Constant) and field == "value" and item in ALLOWED_NAMES:
                    continue
                places.append(f"{line}: {' '.join(item.split())[:100]}")
    return places


def text_places(source: str, names: Iterable[str]) -> list[str]:
    """Name each line that is not a comment and holds a machine name."""
    refused = tuple(names)
    return [f"{number}: {line.strip()[:100]}" for number, line in enumerate(source.splitlines(), 1)
            if may_name_a_machine(line, refused) and not line.lstrip().startswith(COMMENT_STARTS)]


def file_places(relative: str, source: str, tree: ast.Module | None, names: Iterable[str]) -> list[str]:
    """Scan one file; a Python file that does not parse is a floor failure, reported by its own test."""
    if relative.endswith(".py"):
        return [] if tree is None else python_places(tree, names)
    return text_places(source, names)


def machine_name_failures(found: Mapping[str, list[str]], open_files: Mapping[str, str] = OPEN_FILES) -> list[str]:
    """Fail each place outside the open files, and each open file with no place left."""
    failures = [f"{relative}:{place}: read the machine name with scripts.lib.machines"
                for relative, places in sorted(found.items()) if places and relative not in open_files
                for place in places]
    failures.extend(f"{relative}: no machine name is left; remove it from OPEN_FILES"
                    for relative in sorted(open_files) if not found.get(relative))
    return failures


class MachineNameScanTests(unittest.TestCase):
    NAMES: tuple[str, ...] = ("homebox", "home-host-1")

    def places(self, source: str) -> list[str]:
        return python_places(ast.parse(textwrap.dedent(source)), self.NAMES)

    def test_a_value_or_a_code_name_fails(self) -> None:
        self.assertEqual(self.places('if host == "homebox":\n    pass\n'), ["1: homebox"])
        self.assertEqual(self.places("class HomeboxOnly:\n    pass\n"), ["1: HomeboxOnly"])
        self.assertEqual(self.places('x = f"on Home-Host-1 {y}"\n'), ["1: on Home-Host-1"])
        self.assertEqual(self.places("def run(on_homebox: bool) -> None:\n    pass\n"), ["1: on_homebox"])

    def test_comments_and_docstrings_pass(self) -> None:
        source = '''
            """Run on homebox."""
            # homebox only
            def run() -> None:
                """Start on homebox."""
                value = "other"
            '''
        self.assertEqual(self.places(source), [])

    def test_an_allowed_saved_name_passes_only_as_a_value(self) -> None:
        allowed = next(iter(ALLOWED_NAMES))
        self.assertEqual(python_places(ast.parse(f'x = "{allowed}"\n'), refused_names()), [])
        self.assertNotEqual(python_places(ast.parse(f"{allowed} = 1\n"), refused_names()), [])

    def test_text_files_fail_each_line_that_is_not_a_comment(self) -> None:
        source = "# runs on homebox\nssh homebox true\n  // homebox\n<!-- homebox -->\nhost=Home-Host-1\n"
        self.assertEqual(text_places(source, self.NAMES), ["2: ssh homebox true", "5: host=Home-Host-1"])

    def test_test_code_and_data_are_not_scanned(self) -> None:
        for relative in ("scripts/a/test_b.py", "scripts/a/b_test_support.py", "scripts/a/fixtures/c.json",
                         "scripts/a/tests/d.py", "scripts/a/notes.md", "scripts/a/e.svg"):
            with self.subTest(relative=relative):
                self.assertFalse(scans_machine_names(relative))
        for relative in ("scripts/a/b.py", "scripts/a/run.sh", "scripts/a/page.html", "scripts/lint/lint"):
            with self.subTest(relative=relative):
                self.assertTrue(scans_machine_names(relative))

    def test_a_new_place_fails_and_an_open_file_must_still_name_a_machine(self) -> None:
        found = {"scripts/a.py": ["3: homebox"], "scripts/b.py": ["4: homebox"], "scripts/c.py": []}
        open_files = {"scripts/a.py": "queue", "scripts/c.py": "report"}
        self.assertEqual(machine_name_failures(found, open_files), [
            "scripts/b.py:4: homebox: read the machine name with scripts.lib.machines",
            "scripts/c.py: no machine name is left; remove it from OPEN_FILES",
        ])

    def test_the_refused_names_come_from_configuration(self) -> None:
        with mock.patch.dict(os.environ, {"CONF_DIR": str(ROOT / "config")}):
            home = machines.home_machine()
        self.assertIn(home.casefold(), refused_names())


class HomeMachineTests(unittest.TestCase):
    def configured(self, targets: str, machines_text: str) -> str:
        with tempfile.TemporaryDirectory() as folder:
            _ = (Path(folder) / "build_targets.conf").write_text(targets, encoding="utf-8")
            _ = (Path(folder) / "machines.conf").write_text(machines_text, encoding="utf-8")
            with mock.patch.dict(os.environ, {"CONF_DIR": folder}):
                return machines.home_machine()

    def test_the_one_local_target_is_the_home_machine(self) -> None:
        targets = "targets=box,laptop\nkind.box=local\nkind.laptop=ssh\n"
        self.assertEqual(self.configured(targets, "aliases=box laptop\nbox.hosts=box-1\n"), "box")

    def test_two_local_targets_are_refused(self) -> None:
        targets = "targets=box,laptop\nkind.box=local\nkind.laptop=local\n"
        with self.assertRaisesRegex(conf.Unusable, "expected one target of kind local, found 2"):
            _ = self.configured(targets, "aliases=box laptop\n")

    def test_a_local_target_that_is_no_workstation_is_refused(self) -> None:
        with self.assertRaisesRegex(conf.Unusable, "is not a workstation alias"):
            _ = self.configured("targets=box\nkind.box=local\n", "aliases=laptop\n")


if __name__ == "__main__":
    _ = unittest.main()

"""Scripts read machine names from configuration, never from a literal (List 846).

The refused names come from configuration: the home machine, its host names, and
each host name in machines.conf. A Python name or string that holds one fails; a
comment or a docstring passes. In shell, JS, HTML and JSON files, a line that is
not a comment fails. config/, docs/, Markdown and test files are out of scope.

OPEN_FILES holds the files that still have a literal name. Each owner removes its
files from the list in its own fix. A place in any other file fails at once.
"""

from __future__ import annotations

import io
import subprocess
import tempfile
import tokenize
import unittest
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath
from typing import final

from scripts.build_targets import build_targets
from scripts.lib import machines

REPOSITORY = Path(__file__).resolve().parents[2]
TEXT_SUFFIXES = {".sh": "#", ".bash": "#", ".zsh": "#", ".js": "//", ".mjs": "//", ".html": "<!--", ".json": ""}
JS_COMMENTS = ("//", "/*", "*")
OUT_OF_SCOPE_FOLDERS = ("config", "docs")
DOCSTRING_BEFORE = {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}
SKIPPED_TOKENS = {tokenize.NL, tokenize.COMMENT}
OPEN_FILES = frozenset((
    "scripts/accounts/account_faults.py",
    "scripts/accounts/accounts.py",
    "scripts/accounts/new_account.py",
    "scripts/accounts/next_moves.py",
    "scripts/accounts/role_map.py",
    "scripts/agents/inventory.py",
    "scripts/agents/shutdown.py",
    "scripts/aws_target/aws_page.py",
    "scripts/aws_target/aws_prices.html",
    "scripts/aws_target/aws_target.py",
    "scripts/aws_target/console_help.py",
    "scripts/aws_target/gate_box.py",
    "scripts/aws_target/gpu_size_trial.py",
    "scripts/aws_target/hana_placement_adapter.py",
    "scripts/aws_target/plan_identity.py",
    "scripts/backup/state_backup.py",
    "scripts/build_hold/build_hold.py",
    "scripts/build_hold/hold_applies.py",
    "scripts/build_hold/hold_enforcer.py",
    "scripts/build_hold/install_cargo_wrapper.sh",
    "scripts/build_queue/admission_client.py",
    "scripts/build_queue/admission_records.py",
    "scripts/build_queue/admission_service.py",
    "scripts/build_queue/builds_page_real_rows.json",
    "scripts/build_queue/first_step.py",
    "scripts/build_queue/head_stall.py",
    "scripts/build_queue/kill_action.py",
    "scripts/build_queue/limits_view.py",
    "scripts/build_queue/memory_feed.py",
    "scripts/build_queue/memory_live.html",
    "scripts/build_queue/memory_page_proof.mjs",
    "scripts/build_queue/placement.py",
    "scripts/build_queue/snapshot_codec.py",
    "scripts/build_queue/target_availability.py",
    "scripts/build_targets/build_targets.py",
    "scripts/build_targets/gate_targets.py",
    "scripts/build_targets/mac_linux.py",
    "scripts/buildlog/aws_report.py",
    "scripts/buildlog/charts.py",
    "scripts/buildlog/cli.py",
    "scripts/buildlog/costs.py",
    "scripts/buildlog/health.py",
    "scripts/buildlog/holds.py",
    "scripts/buildlog/index.py",
    "scripts/buildlog/mac_idle.py",
    "scripts/buildlog/mac_idle_alert.py",
    "scripts/buildlog/mac_outcome.py",
    "scripts/buildlog/mac_report.py",
    "scripts/buildlog/machine_facts.py",
    "scripts/buildlog/machine_watch.py",
    "scripts/buildlog/memory.py",
    "scripts/buildlog/moments.py",
    "scripts/buildlog/record.py",
    "scripts/buildlog/report.py",
    "scripts/buildlog/sync.py",
    "scripts/buildlog/vault_pull.py",
    "scripts/copies/copies.py",
    "scripts/direct/phase_process.py",
    "scripts/direct/phase_wait_holder.py",
    "scripts/direct/recorder_fixture.py",
    "scripts/direct/step_record.py",
    "scripts/direct/verify.sh",
    "scripts/direct/verify_saved.py",
    "scripts/disks/cleanup_old_folders.py",
    "scripts/feature_log/feature_log.py",
    "scripts/feature_log/inventory.py",
    "scripts/hana_instances/hana_instances.py",
    "scripts/hooks/mac_files.py",
    "scripts/hooks/pre-tool-use-brp-launch-gate.sh",
    "scripts/hooks/pre-tool-use-build-hold-guard.py",
    "scripts/lib/build_steps.py",
    "scripts/lib/conf_fixture.py",
    "scripts/lib/live_settings.py",
    "scripts/lib/live_state_tests.py",
    "scripts/lib/main_publish.py",
    "scripts/lib/zone.py",
    "scripts/lint/memory_admit.py",
    "scripts/lint/sweep.py",
    "scripts/mac_test/audit.py",
    "scripts/mac_test/copy_watch.py",
    "scripts/mac_test/floor_claims.py",
    "scripts/mac_test/offload.py",
    "scripts/maintenance/agent_notes_job.py",
    "scripts/message/notifier.sh",
    "scripts/message/rca.py",
    "scripts/message/review_hold.py",
    "scripts/message/send.py",
    "scripts/message/send_later.py",
    "scripts/monitor/monitor-macos.sh",
    "scripts/monitor/monitor.sh",
    "scripts/notify/auto_silence.py",
    "scripts/notify/push_catalog.py",
    "scripts/notify/push_reference.py",
    "scripts/notify/push_texts_reviewed.json",
    "scripts/notify/pushover.py",
    "scripts/notify/silence.py",
    "scripts/production/fake_ssh.py",
    "scripts/production/gate.py",
    "scripts/production/gate_rename_deploy/deploy_gate_rename.py",
    "scripts/production/gate_rename_deploy/move_gate_state.py",
    "scripts/production/hand_made.py",
    "scripts/production/hand_made_guest.py",
    "scripts/production/hand_made_mac.py",
    "scripts/production/land_runs.py",
    "scripts/production/log_backup.py",
    "scripts/production/staff.py",
    "scripts/production/the_list.py",
    "scripts/rebuild/need.py",
    "scripts/review_links/branch_page.py",
    "scripts/review_links/for_you.py",
    "scripts/review_links/go_ledger.py",
    "scripts/review_links/new_item.py",
    "scripts/review_links/reply_tokens.py",
    "scripts/review_links/serve.py",
    "scripts/shot_report/changes.py",
    "scripts/shot_report/shot_report.py",
    "scripts/statusline/rebuild_row.py",
    "scripts/usage/collect.py",
    "scripts/usage/command_use.py",
    "scripts/usage/context_economy.py",
    "scripts/usage/outcomes.py",
    "scripts/usage/usage_report.py",
    "scripts/usage/waste_watch.py",
    "scripts/validate_and_push/validate_ci.sh",
    "scripts/whoami/hana_runner_token.py",
    "scripts/whoami/quota_alert.py",
    "scripts/whoami/token_expiry.py",
    "scripts/worktree/worktrees.py",
    "settings.json",
))


@dataclass(frozen=True)
class Place:
    path: str
    line: int
    text: str


def refused_names() -> tuple[str, ...]:
    """Read the names to refuse: the home machine, its host names, and each configured host name."""
    home = build_targets.local_target().name
    names = [home]
    for workstation in machines.workstations():
        names.extend(workstation.host_names)
    return tuple(dict.fromkeys(name.casefold() for name in names if name))


def in_scope(path: str) -> bool:
    """Leave out config, docs, Markdown and test files."""
    parts = PurePosixPath(path).parts
    name = parts[-1]
    if parts[0] in OUT_OF_SCOPE_FOLDERS or name.endswith(".md"):
        return False
    if name.startswith("test_") or name.endswith("_test.py") or "test_support" in name:
        return False
    return "fixtures" not in parts


def _holds(text: str, names: Sequence[str]) -> bool:
    folded = text.casefold()
    return any(name in folded for name in names)


def python_places(path: str, source: str, names: Sequence[str]) -> list[Place]:
    """Find name and string tokens that hold a refused name; comments and docstrings pass."""
    tokens = [token for token in tokenize.generate_tokens(io.StringIO(source).readline)]
    significant = [token for token in tokens if token.type not in SKIPPED_TOKENS]
    found: list[Place] = []
    for index, token in enumerate(significant):
        if token.type not in (tokenize.NAME, tokenize.STRING, tokenize.FSTRING_MIDDLE):
            continue
        if not _holds(token.string, names):
            continue
        if token.type == tokenize.STRING:
            before = significant[index - 1].type if index else tokenize.ENCODING
            after = significant[index + 1].type if index + 1 < len(significant) else tokenize.ENDMARKER
            if before in DOCSTRING_BEFORE and after in (tokenize.NEWLINE, tokenize.ENDMARKER):
                continue
        found.append(Place(path, token.start[0], token.line.strip()))
    return found


def _comment(line: str, marker: str) -> bool:
    stripped = line.lstrip()
    if marker == "//":
        return stripped.startswith(JS_COMMENTS)
    if marker == "<!--":
        return stripped.startswith(("<!--", *JS_COMMENTS))
    return bool(marker) and stripped.startswith(marker)


def text_places(path: str, source: str, marker: str, names: Sequence[str]) -> list[Place]:
    """Find lines that hold a refused name and are not comments."""
    return [Place(path, number, line.strip()) for number, line in enumerate(source.splitlines(), start=1)
            if _holds(line, names) and not _comment(line, marker)]


def _marker(path: str, source: str) -> str | None:
    suffix = PurePosixPath(path).suffix
    if suffix in TEXT_SUFFIXES:
        return TEXT_SUFFIXES[suffix]
    first = source.split("\n", 1)[0]
    if not suffix and first.startswith("#!") and ("sh" in first.rsplit("/", 1)[-1]):
        return "#"
    return None


def file_places(root: Path, path: str, names: Sequence[str]) -> list[Place]:
    """Find the places of one tracked file."""
    full = root / path
    if full.is_symlink() or not full.is_file():
        return []
    try:
        source = full.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []
    if path.endswith(".py") or source.startswith("#!/usr/bin/env python"):
        return python_places(path, source, names)
    marker = _marker(path, source)
    return [] if marker is None else text_places(path, source, marker, names)


def tracked_files(root: Path) -> tuple[str, ...]:
    output = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True,
                            text=True).stdout
    return tuple(path for path in output.split("\0") if path and in_scope(path))


def places(root: Path, paths: Iterable[str], names: Sequence[str]) -> list[Place]:
    return [place for path in paths for place in file_places(root, path, names)]


@cache
def repository_places() -> tuple[Place, ...]:
    """Scan the repository once for all tests of this module."""
    return tuple(places(REPOSITORY, tracked_files(REPOSITORY), refused_names()))


@final
class MachineNamesFromConfigTests(unittest.TestCase):
    def test_no_new_file_holds_a_literal_machine_name(self) -> None:
        new = [place for place in repository_places() if place.path not in OPEN_FILES]
        self.assertEqual([], [f"{place.path}:{place.line}: {place.text}" for place in new],
                         "read the machine name with scripts.lib.machines")

    def test_each_open_file_still_holds_a_literal_machine_name(self) -> None:
        holding = {place.path for place in repository_places()}
        self.assertEqual([], sorted(OPEN_FILES - holding), "remove these files from OPEN_FILES in this test")

    def test_python_names_and_strings_fail_and_comments_and_docstrings_pass(self) -> None:
        names = ("home-box",)
        source = ('"""Runs on home-box."""\n'
                  "# home-box is the home machine\n"
                  "def run(host: str) -> bool:\n"
                  '    """Check the host for home-box."""\n'
                  '    return host == "home-box"\n'
                  "HOME_BOX_ONLY = home_box_reader = 1\n"
                  'label = f"on home-box {1}"\n')
        found = python_places("scripts/fixture.py", source, names)
        self.assertEqual([5, 7], [place.line for place in found])
        self.assertEqual([], python_places("scripts/fixture.py", "home_box = 1\n", names))
        self.assertEqual([1], [place.line for place in python_places("scripts/fixture.py", "home_box = 1\n",
                                                                     ("home_box",))])

    def test_text_files_fail_on_a_line_that_is_not_a_comment(self) -> None:
        names = ("home-box",)
        shell = "#!/bin/sh\n# runs on home-box\nssh home-box true\n"
        self.assertEqual([3], [place.line for place in text_places("scripts/a.sh", shell, "#", names)])
        script = "// home-box only\nconst host = 'home-box';\n"
        self.assertEqual([2], [place.line for place in text_places("scripts/a.js", script, "//", names)])
        self.assertEqual([1], [place.line for place in text_places("scripts/a.json", '{"host": "home-box"}\n', "",
                                                                   names)])

    def test_a_new_script_with_the_name_fails_and_out_of_scope_files_pass(self) -> None:
        names = ("home-box",)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "scripts").mkdir()
            _ = (root / "scripts" / "new.py").write_text('HOST = "home-box"\n', encoding="utf-8")
            _ = (root / "scripts" / "tool").write_text("#!/usr/bin/env bash\nssh home-box\n", encoding="utf-8")
            found = places(root, ("scripts/new.py", "scripts/tool"), names)
            self.assertEqual(["scripts/new.py", "scripts/tool"], [place.path for place in found])
        for path in ("config/machines.conf", "docs/a.py", "scripts/a.md", "scripts/x/test_a.py",
                     "scripts/x/a_test_support.py", "scripts/x/fixtures/a.json"):
            with self.subTest(path=path):
                self.assertFalse(in_scope(path))
        self.assertTrue(in_scope("scripts/x/a.py"))


if __name__ == "__main__":
    _ = unittest.main()

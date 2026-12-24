"""Scripts read machine names from configuration, never from a literal (List 846).

The refused names come from configuration: the home machine, its host names, and
each host name in machines.conf. A Python name or string that holds one fails; a
comment or a docstring passes. In shell, JS, HTML and JSON files, a line that is
not a comment fails. config/, docs/, Markdown and test files are out of scope.

OPEN_FILES holds the files that still have a literal name. Each owner removes its
files from the list in its own fix. A place in any other file fails at once.
"""

from __future__ import annotations

import ast
import io
import os
import subprocess
import tempfile
import tokenize
import unittest
from contextlib import nullcontext
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath
from typing import final
from unittest import mock

from scripts.aws_target import cloud_gate_run
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_wire as wire, execution_identity, first_step, memory_feed, placement
from scripts.build_queue.admission_client import RESERVED_STEP_ENV, OuterReservation
from scripts.build_queue.placement_test_support import PlacementFixture
from scripts.build_targets import mac_linux, target_config
from scripts.lib import build_folders, conf, machines
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test.claim_state import RepositoryScope
from scripts.production import gate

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
    "scripts/agents/staff_record.py",  # The staff authority constant moved from staff.py.
    "scripts/agents/unit_retirement.py",  # unit_machine_is_local moved from shutdown.py.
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
    "scripts/production/hand_made.py",
    "scripts/production/hand_made_guest.py",
    "scripts/production/hand_made_mac.py",
    "scripts/production/log_backup.py",
    "scripts/production/the_list.py",
    "scripts/rebuild/need.py",
    "scripts/review_links/branch_page.py",
    "scripts/review_links/for_you.py",
    "scripts/review_links/new_item.py",
    "scripts/review_links/reply_tokens.py",
    "scripts/shot_report/changes.py",
    "scripts/shot_report/shot_report.py",
    "scripts/statusline/rebuild_row.py",
    "scripts/usage/collect.py",
    "scripts/usage/command_use.py",
    "scripts/usage/context_economy.py",
    "scripts/usage/outcomes.py",
    "scripts/usage/usage_report.py",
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
    home = target_config.local_target().name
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
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    if not _holds(source, names):
        # Preserve tokenizer errors without storing tokens that cannot match.
        _ = deque(tokens, maxlen=0)
        return []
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


GATE_MACHINE_NAMES = {"natedev", "mac-linux", "aws", "claude-aws"}
GATE_MACHINE_CONSTANTS = {"NATEDEV", "NATEDEV_TARGET", "MAC_LINUX_TARGET", "AWS_TARGET", "CLOUD_GATE_TARGET",
                          "GUEST_GATE_REASON_LABEL"}


def gate_machine_name_places(path: str, source: str, allowed: set[tuple[str, str]]) -> list[str]:
    """Find fixed machine names and imports in the gate placement code."""
    lines = source.splitlines()
    tree = ast.parse(source, filename=path)
    docstrings = {node.value for node in ast.walk(tree) if isinstance(node, ast.Expr)
                  and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)}
    found: dict[int, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.stmt, ast.expr)):
            continue
        fixed_literal = (isinstance(node, ast.Constant) and isinstance(node.value, str)
                         and node not in docstrings and node.value in GATE_MACHINE_NAMES)
        fixed_import = isinstance(node, ast.ImportFrom) and any(alias.name in GATE_MACHINE_CONSTANTS for alias in node.names)
        fixed_attribute = isinstance(node, ast.Attribute) and node.attr in GATE_MACHINE_CONSTANTS
        fixed_name = (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                      and node.id == "GUEST_GATE_REASON_LABEL")
        if fixed_literal or fixed_import or fixed_attribute or fixed_name:
            line_number = node.lineno
            line = lines[line_number - 1].strip()
            if (path, line) not in allowed:
                found[line_number] = f"{path}:{line_number}: {line}"
    return [found[number] for number in sorted(found)]


@final
class MachineNamesFromConfigTests(unittest.TestCase):
    def test_gate_placement_uses_registry_providers(self) -> None:
        files = (
            "scripts/build_queue/admission_service.py",
            "scripts/build_queue/first_step.py",
            "scripts/build_queue/memory_feed.py",
            "scripts/build_queue/placement.py",
            "scripts/build_targets/build_targets.py",
            "scripts/build_targets/gate_targets.py",
            "scripts/build_targets/target_config.py",
            "scripts/lib/build_steps.py",
            "scripts/production/gate.py",
        )
        legacy_literals = {
            ("scripts/build_queue/placement.py", 'LOCAL_GATE_REASON_LABEL = "natedev"'),
            ("scripts/build_queue/placement.py", 'GUEST_GATE_REASON_LABEL = "mac-linux"'),
            ("scripts/build_queue/placement.py", 'SCALER_GATE_REASON_LABEL = "aws"'),
            ("scripts/build_queue/placement.py", "GATE_REASON_LABELS = (LOCAL_GATE_REASON_LABEL, GUEST_GATE_REASON_LABEL, SCALER_GATE_REASON_LABEL)"),
            ("scripts/build_queue/placement.py", 'return name == "mac-linux"'),
            ("scripts/build_targets/gate_targets.py", "return placement.GUEST_GATE_REASON_LABEL if target_config.is_gate_guest(target) else None"),
            ("scripts/build_targets/target_config.py", 'return ssh_target_state_directory("mac-linux") / "end-proofs.jsonl"'),
            ("scripts/build_targets/target_config.py", 'if name == "aws" or settings.name == "aws_target.conf":'),
        }
        # These paths and controls predate the gate target registry.
        legacy_literals.update(("scripts/build_queue/admission_service.py", line) for line in (
            'state_target = eligibility.MAC_LINUX_TARGET',
            'if sender.send("natedev", message):',
            'if self.host != "natedev":',
            'if self.host == "natedev" and (floor := config.free_floor_gib) is not None:',
            'if self.host == "natedev" and starts and isinstance(room := result.policy.room, records.MemoryRoom):',
            'directory = target_config.ssh_target_state_directory("aws").resolve()',
            'str(target_config.ssh_target_state_directory("aws"))]',
            'missing = target_config.MissingLane(target_config.lane_key("natedev", repository_name))',
        ))
        legacy_literals.update(("scripts/build_targets/build_targets.py", line) for line in (
            'if args.target and args.target != "natedev":',
            'if args.target == "natedev":',
        ))
        # The Builds page keeps the names for saved rows, colors, and state paths.
        legacy_literals.update(("scripts/build_queue/memory_feed.py", line) for line in (
            'LOCAL_TARGET = "natedev"',
            'AWS_MACHINE_TARGETS = {"aws", "claude-aws", "hana-gpu"}',
            'target: Literal["mac-linux"]',
            'placement.GUEST_GATE_REASON_LABEL: "ssh",',
            'return placement.GUEST_GATE_REASON_LABEL',
            'identity = [placement.GUEST_GATE_REASON_LABEL, row.get("started_at", 0)]',
            'return GatePlacementRoute(names, (placement.GUEST_GATE_REASON_LABEL,))',
            '"machine": placement.GUEST_GATE_REASON_LABEL if guest_gate else admission_records.execution_host(step, machine),',
            'remote_row["guest_run"] = {"target": placement.GUEST_GATE_REASON_LABEL, "attempt": guest.attempt}',
            'key = f"{placement.GUEST_GATE_REASON_LABEL}:{guest.attempt}" if guest else admission_records.execution_group(step, entry.owner)',
            'identity = [row.get("machine") or "natedev", row.get("kind", "local"), row["pid"],',
            'machine: Literal["aws", ""]',
            'if limit is None or host_name() != "natedev":',
            'if machine != "natedev":',
            '"natedev": color(f"machine_natedev_{name}"), "mac": color(f"machine_mac_{name}"),',
            '"aws": color(f"machine_aws_{name}")}}',
            'return target_config.ssh_target_state_directory("aws").resolve()',
            '"detail": identity.unit, "machine": "" if isinstance(cloud.wait, wire.CloudSlotWait) else "aws",',
            'gate_reasons = (gate_target_reasons(cloud.identity.gate_targets, (), ("aws",))',
            '"targets": ["aws"], "machine_waits": []}',
            'aws_wait = MachineWait(machine="aws", place=entry.wait.state, reason="launch")',
            'aws_wait = MachineWait(machine="aws", place=aws_slot_place, reason="AWS slot")',
        ))
        found = [place for path in files for place in gate_machine_name_places(
            path, (REPOSITORY / path).read_text(encoding="utf-8"), legacy_literals)]
        self.assertEqual(found, [])

    def test_gate_placement_lint_finds_names_imported_from_other_files(self) -> None:
        path = "scripts/build_targets/gate_targets.py"
        source = ("from scripts.mac_test.eligibility import MAC_LINUX_TARGET as guest\n"
                  "from scripts.mac_test import eligibility\n"
                  "target = eligibility.MAC_LINUX_TARGET\n"
                  "from scripts.build_queue.placement import GUEST_GATE_REASON_LABEL as recorded_guest\n"
                  "if request.target == placement.GUEST_GATE_REASON_LABEL: pass\n"
                  'target = "claude-aws"\n')
        self.assertEqual(gate_machine_name_places(path, source, set()), [
            f"{path}:1: from scripts.mac_test.eligibility import MAC_LINUX_TARGET as guest",
            f"{path}:3: target = eligibility.MAC_LINUX_TARGET",
            f"{path}:4: from scripts.build_queue.placement import GUEST_GATE_REASON_LABEL as recorded_guest",
            f"{path}:5: if request.target == placement.GUEST_GATE_REASON_LABEL: pass",
            f'{path}:6: target = "claude-aws"',
        ])

    def test_no_new_file_holds_a_literal_machine_name(self) -> None:
        # Main uses this exact text for current and saved AWS-first reasons.
        aws_first_text = "AWS is on; natedev and Mac Linux take Claude gates only while AWS is off"
        aws_first_reasons = {("scripts/build_targets/gate_targets.py", f'{name} = "{aws_first_text}"')
                             for name in ("AWS_FIRST_REASON", "KEPT_AWS_FIRST_REASON")}
        no_handoff_reason = ("scripts/build_targets/gate_targets.py",
            'NO_HANDOFF_REASON = "a gate without a prepared handoff runs only on natedev or mac-linux"')
        reason_text = aws_first_reasons | {no_handoff_reason}
        new = [place for place in repository_places()
               if place.path not in OPEN_FILES and (place.path, place.text) not in reason_text]
        self.assertEqual([], [f"{place.path}:{place.line}: {place.text}" for place in new],
                         "read the machine name with scripts.lib.machines")

    def test_each_open_file_still_holds_a_literal_machine_name(self) -> None:
        holding = {place.path for place in repository_places()}
        self.assertEqual([], sorted(OPEN_FILES - holding), "remove these files from OPEN_FILES in this test")

    def test_incomplete_python_without_a_machine_name_raises(self) -> None:
        with self.assertRaises(tokenize.TokenError):
            _ = python_places("scripts/fixture.py", "x = (", ("home-box",))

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


class GateRegistryContractTests(unittest.TestCase):
    def test_gate_selects_a_renamed_guest_with_guest_settings(self) -> None:
        with PlacementFixture() as fixture:
            registry = fixture.root / "build_targets.conf"
            _ = write_config_fixture(registry,
                "targets=fixture-guest,natedev\nkind.fixture-guest=ssh\nplatform.fixture-guest=linux\n"
                + "settings.fixture-guest=fixture-guest.conf\nenabled.fixture-guest=on\n"
                + "lanes.fixture-guest.claude_commands=1\n")
            _ = write_config_fixture(fixture.root / "fixture-guest.conf",
                "ssh.hops=fixture-mac fixture-linux\nguest.user=fixture\n", template="mac_linux")
            with (mock.patch.object(build_folders, "repo_word", return_value="claude")):
                selected = first_step.gate_targets(("gate.py", "--tests-only"), fixture.root)
            self.assertEqual(selected.names, ("fixture-guest", "natedev"))

    def test_gate_refuses_invalid_settings_for_the_only_enabled_guest(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-guest\nkind.fixture-guest=ssh\nplatform.fixture-guest=linux\n"
                + "settings.fixture-guest=fixture-guest.conf\nenabled.fixture-guest=on\n"
                + "lanes.fixture-guest.claude_commands=1\n")
            _ = write_config_fixture(fixture.root / "fixture-guest.conf",
                "ssh.hops=fixture-mac fixture-linux\nguest.user=fixture\ntest.jobs=0\n", template="mac_linux")
            with (mock.patch.object(build_folders, "repo_word", return_value="claude"),
                  self.assertRaises(first_step.FirstStepRefused)):
                _ = first_step.gate_targets(("gate.py", "--tests-only"), fixture.root)

    def test_a_checked_ssh_assignment_dispatches_after_its_name_becomes_local(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-home\nkind.fixture-home=local\nplatform.fixture-home=linux\nenabled.fixture-home=on\n")
            destination = placement.PlacementDestination("ssh", "fixture-home", "fixture-linux", RepositoryScope("claude"), 1)
            assignment = placement.PlacementAssignment("episode", "attempt", destination,
                execution_identity.SourceKeyKnown("key"), placement.SubmittingOwner("host", 1, "1"), NoOwningSession(), 1)
            result = gate.GateRun((), 0, 0, tests_reused=True)
            with (mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                  mock.patch.object(gate, "checked_git", return_value="fixture-head"),
                  mock.patch.object(mac_linux, "route", return_value=result) as guest,
                  mock.patch.object(gate, "run_suites", side_effect=AssertionError("The checked SSH gate ran locally"))):
                target = gate.placement_target(wire.Assignment(assignment))
                self.assertIs(gate.run_gate_suites(fixture.root, target=target), result)
            guest.assert_called_once()
            self.assertEqual(guest.call_args.kwargs["assignment"], assignment)

    def test_gate_refuses_an_ssh_assignment_outside_the_guest_scope(self) -> None:
        destination = placement.PlacementDestination("ssh", "fixture-ssh", "fixture-linux", RepositoryScope("hana"), 1)
        assignment = placement.PlacementAssignment("episode", "attempt", destination,
            execution_identity.SourceKeyKnown("key"), placement.SubmittingOwner("host", 1, "1"), NoOwningSession(), 1)
        with self.assertRaisesRegex(gate.GateAssignmentRefused, "does not support the assigned provider ssh"):
            _ = gate.placement_target(wire.Assignment(assignment))

    def test_gate_uses_a_renamed_scaler_with_a_claude_lane(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-scaler,natedev\nkind.fixture-scaler=scaler\nenabled.fixture-scaler=on\n"
                + "settings.fixture-scaler=cloud_gate.conf\nlanes.fixture-scaler.claude_commands=1\n"
                + "needs.fixture-scaler.claude_commands=cpu\ncap.fixture-scaler.claude_commands=0.25\n")
            _ = write_config_fixture(fixture.root / "cloud_gate.conf")
            with (mock.patch.object(build_folders, "repo_word", return_value="claude")):
                selected = first_step.gate_targets(("gate.py", "--tests-only"), fixture.root)
            self.assertEqual(selected.names, ("fixture-scaler", "natedev"))

    def test_named_gate_uses_its_parent_when_the_registry_has_no_local_target(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-scaler\nkind.fixture-scaler=scaler\nsettings.fixture-scaler=cloud_gate.conf\n")
            tests = fixture.root / "scripts/fixture"
            tests.mkdir(parents=True)
            (tests / "test_ok.py").touch()
            parent = OuterReservation("parent", os.getpid())
            result = gate.GateRun((), 0, 0, tests_reused=True)
            with (mock.patch.dict(os.environ, {RESERVED_STEP_ENV: "parent"}),
                  mock.patch.object(gate, "outer_reservation", return_value=parent),
                  mock.patch.object(first_step, "report_parent_gate_targets", return_value=nullcontext()) as confirm,
                  mock.patch.object(first_step, "admitted_run") as admit,
                  mock.patch.object(gate, "run_suites", return_value=result) as run):
                self.assertEqual(gate.main(["--tests-only", "--repo", str(fixture.root),
                                            "--module", "fixture/test_ok.py"]), 0)
            admit.assert_not_called()
            confirm.assert_called_once_with(parent)
            run.assert_called_once()

    def test_a_non_claude_gate_runs_locally_without_a_local_registration(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-scaler\nkind.fixture-scaler=scaler\nsettings.fixture-scaler=cloud_gate.conf\n")
            args = gate.GateArguments(repo=str(fixture.root), tests_only=True, prepared_copy=True,
                                      command=("gate.py", "--tests-only"))
            result = gate.GateRun((), 0, 0, tests_reused=True)
            with (mock.patch.object(build_folders, "repo_word", return_value="hana"),
                  mock.patch.object(gate, "current_gate_placement", return_value=gate.NO_GATE_ASSIGNMENT),
                  mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                  mock.patch.object(first_step, "admitted_run") as admit,
                  mock.patch.object(gate, "run_suites", return_value=result) as run):
                with gate.gate_suite_target(args, fixture.root, gate.checked_gate_target(args)) as target:
                    assert isinstance(target, gate.LocalGateTarget), target
                    self.assertIs(gate.run_gate_suites(fixture.root, target=target), result)
            admit.assert_not_called()
            run.assert_called_once()

    def test_saved_selection_names_the_renamed_local_provider(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-home\nkind.fixture-home=local\nplatform.fixture-home=linux\n")
            targets = placement.GateTargets(("fixture-home",), (("mac-linux", "off"), ("aws", "off")))
            reasons = memory_feed.gate_target_reasons(targets, (), targets.names)
            self.assertEqual(reasons, "mac-linux: the target is off · aws: the target is off")
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=new-home\nkind.new-home=local\nplatform.new-home=linux\n")
            self.assertEqual(memory_feed.gate_target_reasons(targets, (), targets.names), reasons)

    def test_module_isolation_uses_the_configured_local_host(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture-home\nkind.fixture-home=local\nplatform.fixture-home=linux\n"
                + "sync.hosts.fixture-home=fixture-host\n")
            with mock.patch.object(conf, "local_host_key_name", return_value="fixture-host"):
                self.assertTrue(gate._on_local_gate_host())  # pyright: ignore[reportPrivateUsage]
            with mock.patch.object(conf, "local_host_key_name", return_value="fixture-guest"):
                self.assertFalse(gate._on_local_gate_host())  # pyright: ignore[reportPrivateUsage]


if __name__ == "__main__":
    _ = unittest.main()

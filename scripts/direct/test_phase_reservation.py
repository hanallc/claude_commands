#!/usr/bin/env python3
"""Tests for the phase reservation state verbs: enroll, committed, clear, and restore on reopen."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event, current_thread
from typing import cast, final, override
from unittest import mock


from scripts.direct import phase_reservation, plan_history  # noqa: E402
from scripts.agents import worker_lifecycle
from scripts.lib import atomic_file
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_unit_location, isolated_staff_file
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.worktree import worktree_records, worktrees

ACTIVE: dict[str, object] = {"kind": "active", "active_phase_reservation": {
    "reservation_id": "r1", "coordination_run_id": "c1", "phase": "34h", "phase_start_head": "a" * 40}}


def record_unit(test: unittest.TestCase, run: Path, home: Path, phase: str, *, name: str = "reservation") -> None:
    """Record a private unit and its durable run owner."""
    _ = test.enterContext(isolated_staff_file(run / "staff.json", {}))
    _ = (run / "staff.json").write_text(json.dumps({"schema": 2, "rows": []}))
    owner = fixture_member("showrunner", name="reservation")
    row = fixture_unit_location(owner, name, home)
    _ = (run / plan_history.STATE_FILENAME).write_text(json.dumps({
        "owner_staff_id": row.id, "open_phases": [{"id": phase, "status": "active"}]}))


def isolate_fixture_git(test: unittest.TestCase, root: Path) -> None:
    """Use the fixture Git environment for direct commands and their children."""
    # Stop repository discovery at the fixture root, even when TMPDIR sits inside a checkout.
    environment = {**fixture_git_environment(root), "GIT_CEILING_DIRECTORIES": str(root.resolve().parent)}
    _ = test.enterContext(cast(contextlib.AbstractContextManager[object],
                               mock.patch.dict(os.environ, environment, clear=True)))


def model_worktree_environment(root: Path, configuration: Path) -> dict[str, str]:
    """Give worktree creation private roots and records."""
    configuration.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[2] / "config" / "build_folders.conf"
    keys = {line.partition("=")[0].strip() for line in source.read_text(encoding="utf-8").splitlines()}
    roots = "".join(f"{key}={root / ('worktrees' if key == 'roots.workspace' else key.split('.')[1])}\n"
                    for key in sorted(keys) if key.startswith("roots."))
    _ = write_config_fixture(configuration / source.name, roots
                             + "# range: 0..\nlocks.probe_wait_seconds=1\n"
                             + "# range: 0.001..\nlocks.probe_retry_seconds=0.01\n")
    copies = configuration / "copies.conf"
    _ = copies.write_text("# range: 0.001..\ngit_timeout_seconds=30\n")
    templates = root / "git-templates"
    templates.mkdir()
    return {"HOME": str(root), "TMPDIR": str(root), "CONF_DIR": str(configuration), "COPIES_CONFIG": str(copies),
            "WORKTREES_STATE_DIR": str(root / "worktree-records"), "GIT_TEMPLATE_DIR": str(templates)}


def make_fixture_worktree(source: Path, unit: str, short_name: str) -> Path:
    """Create a linked checkout and save its record through the model."""
    main = worktree_records.main_checkout(source)
    _ = subprocess.run(["git", "-C", str(main), "config", "remote.origin.url", str(main.with_suffix(".git"))],
                       check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
    return worktrees.make(main.name, unit, short_name,
                          worktrees.FrozenWorktreeSource(source, phase_reservation.commit_id(source, "HEAD")))


@final
class WorktreeAttributionTests(unittest.TestCase):
    session: Path = Path()
    main: Path = Path()
    first: Path = Path()
    second: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, root)
        self.session = root / "run"
        self.session.mkdir()
        self.main = root / "rust" / "fixture"
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, model_worktree_environment(root, root / "config"))))
        self.main.mkdir(parents=True)
        for command in (
            ["init", "-q", "-b", "main"],
            ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "base"],
        ):
            _ = subprocess.run(["git", "-C", str(self.main), *command], check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)
        self.first = make_fixture_worktree(self.main, "reservation", "home")
        self.second = make_fixture_worktree(self.main, "reservation", "p2")
        record_unit(self, self.session, self.first, "1")

    def phases(self, worktrees: dict[str, Path]) -> list[phase_reservation.OpenPhase]:
        records = [{"id": name, "instance_id": name, "status": "active"} for name in ("1", "2")]
        state = cast(dict[str, object], json.loads((self.session / plan_history.STATE_FILENAME).read_text()))
        state["open_phases"] = records
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps(state))
        for name in ("1", "2"):
            directory = phase_reservation.phase_directory(self.session, name)
            directory.mkdir(parents=True)
            _ = (directory / phase_reservation.FILES_FILE).write_text("scripts/direct/verify.sh\n")
        for name, worktree in worktrees.items():
            code, errors = self.claim(name, worktree)
            self.assertEqual(code, 0, errors)
        return phase_reservation.open_phases(self.session)

    def claim(self, phase: str, root: Path | None = None) -> tuple[int, str]:
        output, errors = io.StringIO(), io.StringIO()
        args = ["claim", "--session-dir", str(self.session), "--phase", phase]
        if root is not None:
            args.extend(["--repo", str(root)])
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = phase_reservation.main(args)
        return code, errors.getvalue()

    def test_claim_records_the_model_worktree(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "2")
        self.assertEqual(self.claim("2", self.second), (0, ""))
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(self.second) + "\n")

    def test_claim_moves_from_home_before_the_first_touch(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        override_file = directory / phase_reservation.WORKTREE_FILE
        self.assertFalse(override_file.exists())
        before = {name: (directory / name).read_bytes() for name in
                  (phase_reservation.BASELINE_FILE, phase_reservation.BASELINE_STATUS_FILE)}

        self.assertEqual(self.claim("1", self.second), (0, ""))

        self.assertTrue(override_file.is_file())
        self.assertEqual(override_file.read_text(), str(self.second) + "\n")
        self.assertEqual(phase_reservation.phase_worktree(directory).root, self.second)
        self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)
        hook = Path(__file__).resolve().parents[1] / "hooks" / "pre-tool-use-berth.py"
        decide = cast(Callable[[str], int], runpy.run_path(str(hook))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.second), "tool_input": {
            "command": "*** Begin Patch\n*** Add File: first.txt\n+first touch\n*** End Patch\n"}})
        acquisition = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.second, "HEAD"))
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "director", "UNIT_RUN_DIR": str(self.session)}), \
                mock.patch.object(phase_reservation, "check", return_value=answer) as check:
            self.assertEqual(decide(payload), 0)
        check.assert_called_once_with(self.second, ["first.txt"], "director.phase-1")
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def record_clone(self, phase: str, clone: Path) -> None:
        _ = subprocess.run(["git", "clone", "-q", str(self.first), str(clone)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        directory = phase_reservation.phase_directory(self.session, phase)
        directory.mkdir(parents=True)
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(clone) + "\n")

    def test_claim_moves_a_recorded_clone_to_a_model_worktree(self) -> None:
        for phase, clone in (("2", self.session.parent / "phase-2-clone"),
                             ("3", self.session.parent / "worktrees" / "legacy-home")):
            with self.subTest(clone=clone):
                self.record_clone(phase, clone)
                directory = phase_reservation.phase_directory(self.session, phase)
                baseline = directory / phase_reservation.BASELINE_FILE
                status = directory / phase_reservation.BASELINE_STATUS_FILE
                first_commit = phase_reservation.commit_id(clone, "HEAD") + "\n"
                first_status = "?? first-launch.txt\n"
                _ = baseline.write_text(first_commit)
                _ = status.write_text(first_status)
                if phase == "3":
                    _ = phase_reservation.enroll(directory, phase, "board_ready")

                self.assertEqual(self.claim(phase, self.second), (0, ""))
                self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(self.second) + "\n")
                self.assertEqual(baseline.read_text(), first_commit)
                self.assertEqual(status.read_text(), first_status)

    def test_explicit_claim_moves_a_recorded_model_worktree(self) -> None:
        self.assertEqual(self.claim("2", self.second), (0, ""))
        other = make_fixture_worktree(self.first, "reservation", "p3")
        directory = phase_reservation.phase_directory(self.session, "2")
        baseline = directory / phase_reservation.BASELINE_FILE
        before = baseline.read_bytes()

        self.assertEqual(self.claim("2", other), (0, ""))
        self.assertEqual(phase_reservation.phase_worktree(directory).root, other)
        self.assertEqual(baseline.read_bytes(), before)

    def test_explicit_claim_refuses_a_missing_checkout_with_a_recorded_override(self) -> None:
        self.assertEqual(self.claim("2", self.second), (0, ""))
        removed = self.second.with_name("removed")
        removed.mkdir()
        removed.rmdir()
        directory = phase_reservation.phase_directory(self.session, "2")

        code, errors = self.claim("2", removed)

        self.assertEqual(code, 2)
        self.assertIn(f"{removed}: --repo does not name a Git checkout", errors)
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(self.second) + "\n")
        with mock.patch.object(phase_reservation, "WORKING_DIRECTORY", removed):
            self.assertEqual(self.claim("2"), (0, ""))
        self.assertEqual(phase_reservation.phase_worktree(directory).root, self.second)

    def test_claim_holds_the_phase_lock_during_the_check_and_active_write(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        lock_path = directory / (phase_reservation.BASELINE_FILE + ".lock")
        acquisition = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        write = phase_reservation._write_active  # pyright: ignore[reportPrivateUsage]

        def assert_locked() -> None:
            with lock_path.open("a") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def check(_root: Path, _scopes: list[str], _session: str) -> phase_reservation.CheckAnswer:
            assert_locked()
            return phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition)

        def write_active(path: Path, phase: str, owned: phase_reservation.Acquisition) -> None:
            assert_locked()
            write(path, phase, owned)

        with mock.patch.object(phase_reservation, "check", check), \
                mock.patch.object(phase_reservation, "_write_active", side_effect=write_active) as published:
            self.assertEqual(self.claim("1", self.first), (0, ""))
        published.assert_called_once_with(directory, "1", acquisition)
        code, errors = self.claim("1", self.second)
        self.assertEqual(code, 2)
        self.assertIn("Release the phase reservation", errors)
        self.assertEqual(phase_reservation.phase_worktree(directory).root, self.first)

    def test_claim_refuses_a_recorded_clone_without_a_valid_model_worktree(self) -> None:
        clone = self.session.parent / "phase-2-clone"
        self.record_clone("2", clone)
        directory = phase_reservation.phase_directory(self.session, "2")
        foreign = make_fixture_worktree(self.first, "other-unit", "p3")
        model = self.session.parent / "worktrees" / "<repo>" / "<unit>" / "<short name>"
        outside = f"the checkout is not at {model}"
        for requested, reason in ((clone, outside),
                                  (self.main, outside),
                                  (foreign, "the checkout is for unit 'other-unit'")):
            with self.subTest(requested=requested):
                code, errors = self.claim("2", requested)
                self.assertEqual(code, 2)
                self.assertIn(f"{requested}: {reason}", errors)
                self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(clone) + "\n")
                self.assertFalse((directory / phase_reservation.BASELINE_FILE).exists())

    def test_claim_refuses_to_move_a_phase_with_a_reservation(self) -> None:
        clone = self.session.parent / "phase-2-clone"
        self.record_clone("2", clone)
        self.assertEqual(self.claim("1", self.first), (0, ""))
        for phase, root in (("1", self.first), ("2", clone)):
            with self.subTest(root=root):
                directory = phase_reservation.phase_directory(self.session, phase)
                head = phase_reservation.commit_id(root, "HEAD")
                _ = phase_reservation.enroll(directory, phase, "board_ready")
                self.assertTrue(phase_reservation.record_active(
                    directory, phase_reservation.Acquisition("r1", "c1", head)))

                code, errors = self.claim(phase, self.second)

                self.assertEqual(code, 2)
                self.assertIn(f"state {phase_reservation.ACTIVE!r}", errors)
                self.assertIn("Release the phase reservation, then claim again.", errors)
                self.assertEqual(phase_reservation.phase_worktree(directory).root, root)

    def test_claim_refuses_invalid_requests_for_a_recorded_home(self) -> None:
        self.assertEqual(self.claim("1", self.first), (0, ""))
        directory = phase_reservation.phase_directory(self.session, "1")
        outside = self.session.parent / "outside-git"
        outside.mkdir()
        foreign = make_fixture_worktree(self.first, "other-unit", "p3")
        for requested, reason in ((outside, "--repo does not name a Git checkout"),
                                  (self.main, "the checkout is not at"),
                                  (foreign, "the checkout is for unit 'other-unit'")):
            with self.subTest(requested=requested):
                code, errors = self.claim("1", requested)
                self.assertEqual(code, 2)
                self.assertIn(str(requested), errors)
                self.assertIn(reason, errors)
                self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())

    def test_claim_refuses_a_foreign_replacement_for_a_recorded_legacy_checkout(self) -> None:
        legacy = self.session.parent / "worktrees" / "legacy-home"
        self.record_clone("2", legacy)
        directory = phase_reservation.phase_directory(self.session, "2")
        foreign = make_fixture_worktree(self.first, "other-unit", "p3")

        code, errors = self.claim("2", foreign)

        self.assertEqual(code, 2)
        self.assertIn(f"{foreign}: the checkout is for unit 'other-unit', and the run belongs to 'reservation'", errors)
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(legacy) + "\n")

    def test_claim_refuses_a_non_git_replacement_for_a_recorded_legacy_checkout(self) -> None:
        legacy = self.session.parent / "worktrees" / "legacy-home"
        self.record_clone("2", legacy)
        directory = phase_reservation.phase_directory(self.session, "2")
        worktree_file = directory / phase_reservation.WORKTREE_FILE
        outside = self.session.parent / "outside-git"
        outside.mkdir()

        code, errors = self.claim("2", outside)

        self.assertEqual(code, 2)
        self.assertIn(f"{outside}: --repo does not name a Git checkout", errors)
        self.assertEqual(worktree_file.read_text(), str(legacy) + "\n")

    def test_claim_refuses_an_explicit_non_git_folder_before_recording_a_checkout(self) -> None:
        outside = self.session.parent / "outside-git"
        outside.mkdir()

        code, errors = self.claim("3", outside)

        self.assertEqual(code, 2)
        self.assertIn(f"{outside}: --repo does not name a Git checkout", errors)
        self.assertFalse(phase_reservation.phase_directory(self.session, "3").exists())
        with mock.patch.object(phase_reservation, "WORKING_DIRECTORY", outside):
            self.assertEqual(self.claim("3"), (0, ""))
        self.assertFalse(phase_reservation.phase_directory(self.session, "3").exists())

    def test_claim_tells_a_phase_without_a_reservation_to_clear_its_state(self) -> None:
        clone = self.session.parent / "phase-2-clone"
        self.record_clone("2", clone)
        directory = phase_reservation.phase_directory(self.session, "2")
        _ = phase_reservation.enroll(directory, "2", "unconfigured")

        code, errors = self.claim("2", self.second)

        self.assertEqual(code, 2)
        self.assertIn(f"state {phase_reservation.NOT_ENROLLED!r}", errors)
        self.assertIn("phase_reservation.py clear " + shlex.join(["--session-dir", str(self.session), "--phase", "2"]),
                      errors)
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(clone) + "\n")

    def test_claim_can_clear_legacy_state_before_moving(self) -> None:
        clone = self.session.parent / "phase-2-clone"
        self.record_clone("2", clone)
        directory = phase_reservation.phase_directory(self.session, "2")
        state_file = self.session / phase_reservation.STATE_FILE
        _ = state_file.write_text(json.dumps({"kind": phase_reservation.NOT_ENROLLED, "phase": "2"}))
        baseline = phase_reservation.commit_id(clone, "HEAD") + "\n"
        status = "?? first-launch.txt\n"
        _ = (self.session / phase_reservation.BASELINE_FILE).write_text(baseline)
        _ = (self.session / phase_reservation.BASELINE_STATUS_FILE).write_text(status)

        code, errors = self.claim("2", self.second)

        self.assertEqual(code, 2)
        self.assertIn(str(state_file), errors)
        self.assertIn(f"state {phase_reservation.NOT_ENROLLED!r}", errors)
        self.assertIn("phase_reservation.py clear " + shlex.join(["--session-dir", str(self.session), "--phase", "2"]),
                      errors)
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(clone) + "\n")

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main(["clear", "--session-dir", str(self.session), "--phase", "2"]), 0)
        self.assertFalse(state_file.exists())
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual(self.claim("2", self.second), (0, ""))
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(self.second) + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(), baseline)
        self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), status)

    def test_claim_uses_the_unit_word_from_completed_records(self) -> None:
        main = self.session.parent / ".claude"
        _ = subprocess.run(["git", "clone", "-q", str(self.first), str(main)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(main), "remote", "set-url", "origin",
                            str(main.parent / "claude_commands.git")], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        source = worktrees.FrozenWorktreeSource(main, phase_reservation.commit_id(main, "HEAD"))
        _ = (worktree_records.state_folder() / "invalid.json").write_text("{")
        owned = worktrees.make("claude", "natedev-board", "owned", source)
        ownerless = worktrees.make("claude", "natedev-board", "ownerless", source)
        foreign = worktrees.make("claude", "natedev-other", "foreign", source)
        for checkout, owner in ((owned, "board"), (ownerless, ""), (foreign, "other")):
            record = worktree_records.read_record(worktree_records.record_file(checkout))
            worktrees.write_record(replace(record, owner=owner))
        record_unit(self, self.session, owned, "1", name="board")

        self.assertEqual(self.claim("2", owned), (0, ""))
        self.assertEqual(self.claim("3", ownerless), (0, ""))
        self.assert_model_worktree_refused("4", foreign, "the checkout is for unit 'natedev-other'")

    def test_claim_refuses_a_clone_outside_the_model(self) -> None:
        clone = self.session.parent / "scratch" / "fixture" / "reservation" / "p3"
        clone.parent.mkdir(parents=True)
        _ = subprocess.run(["git", "clone", "-q", str(self.first), str(clone)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        directory = phase_reservation.phase_directory(self.session, "3")
        code, errors = self.claim("3", clone)
        self.assertEqual(code, 2)
        self.assertIn(str(clone), errors)
        self.assertIn("worktrees.py make <repo word> <unit> <new short name>", errors)
        self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
        self.assertFalse((directory / phase_reservation.BASELINE_FILE).exists())

    def assert_claim_refused(self, phase: str, path: Path) -> str:
        code, errors = self.claim(phase, path)
        self.assertEqual(code, 2, errors)
        directory = phase_reservation.phase_directory(self.session, phase)
        self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
        self.assertFalse((directory / phase_reservation.BASELINE_FILE).exists())
        return errors

    def assert_model_worktree_refused(self, phase: str, path: Path, reason: str) -> None:
        errors = self.assert_claim_refused(phase, path)
        self.assertIn(str(path), errors)
        self.assertIn(reason, errors)

    def test_claim_refuses_a_model_path_clone_without_a_record(self) -> None:
        clone = self.second.with_name("p3")
        _ = subprocess.run(["git", "clone", "-q", str(self.first), str(clone)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        self.assert_model_worktree_refused("3", clone, "no completed worktree record")

    def test_claim_refuses_a_recorded_path_linked_to_another_repo(self) -> None:
        foreign = self.main.with_name("foreign")
        for command in (
            ["git", "clone", "-q", str(self.main), str(foreign)],
            ["git", "-C", str(self.first), "worktree", "remove", "--force", str(self.second)],
            ["git", "-C", str(foreign), "worktree", "add", "-qb", "reservation-p2", str(self.second)],
        ):
            _ = subprocess.run(command, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.assert_model_worktree_refused("2", self.second, "does not belong to the main checkout")

    def test_claim_refuses_a_model_worktree_for_another_unit(self) -> None:
        checkout = make_fixture_worktree(self.first, "other-unit", "p3")
        self.assert_model_worktree_refused("3", checkout, "the checkout is for unit 'other-unit'")

    def test_claim_refuses_a_model_worktree_on_another_branch(self) -> None:
        _ = subprocess.run(["git", "-C", str(self.second), "checkout", "-qb", "other-branch"],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.assert_model_worktree_refused("2", self.second, "recorded branch 'reservation-p2'")

    def assert_home_path_refused(self, home: Path, requested: Path) -> None:
        errors = self.assert_claim_refused("1", requested)
        model = self.session.parent / "worktrees" / "<repo>" / "<unit>" / "<short name>"
        self.assertIn(f"{home}: the checkout is not at {model}. {phase_reservation.MOVE_UNIT_HOME}", errors)
        self.assertNotIn("unpack", errors)
        self.assertNotIn("subpath", errors)

    def test_claim_refuses_an_off_model_home(self) -> None:
        shallow_home = self.session.parent / "worktrees" / "claude-natedev-accounts"
        _ = subprocess.run(["git", "clone", "-q", str(self.main), str(shallow_home)], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        for home in (self.main, shallow_home):
            with self.subTest(home=home):
                row = next(row for row in staff.snapshot().rows if row.kind == "unit")
                _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", home), expected=row.worktree)
                self.assert_home_path_refused(home, home)

    def test_claim_refuses_an_off_model_home_with_a_valid_separate_checkout(self) -> None:
        row = next(row for row in staff.snapshot().rows if row.kind == "unit")
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", self.main), expected=row.worktree)
        self.assert_home_path_refused(self.main, self.second)

    def test_claim_refuses_a_home_without_a_git_checkout(self) -> None:
        home = self.session.parent / "non-git-home"
        subdirectory = home / "src"
        subdirectory.mkdir(parents=True)
        row = next(row for row in staff.snapshot().rows if row.kind == "unit")
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", home), expected=row.worktree)
        for requested in (home, subdirectory):
            with self.subTest(requested=requested):
                self.assert_home_path_refused(home, requested)

    def test_claim_refuses_a_model_home_without_a_worktree_record(self) -> None:
        worktree_records.record_file(self.first).unlink()

        errors = self.assert_claim_refused("1", self.second)

        self.assertIn(f"{self.first}: no completed worktree record matches the checkout", errors)
        self.assertIn(phase_reservation.MOVE_UNIT_HOME, errors)

    def test_claim_refuses_a_non_git_path_when_the_run_owner_is_unavailable(self) -> None:
        _ = (self.session / plan_history.STATE_FILENAME).write_text("{}")
        errors = self.assert_claim_refused("1", self.session)
        self.assertIn(f"phase_reservation: {self.session}: run owner is unavailable", errors)

    def test_claim_refuses_a_non_git_path_when_the_run_state_is_missing(self) -> None:
        (self.session / plan_history.STATE_FILENAME).unlink()
        errors = self.assert_claim_refused("1", self.session)
        self.assertIn(f"phase_reservation: {self.session}: run owner is unavailable", errors)

    def test_claim_refuses_a_git_read_failure_inside_the_home(self) -> None:
        with mock.patch.object(phase_reservation, "repository_root", return_value=None):
            errors = self.assert_claim_refused("1", self.first)
        self.assertIn(f"{self.first}: Git cannot read this path inside the worktree model", errors)

    def test_claim_retry_refuses_a_git_read_failure_of_the_recorded_checkout(self) -> None:
        self.assertEqual(self.claim("2", self.second), (0, ""))
        read_root = phase_reservation.repository_root

        def fail_recorded_read(root: Path) -> Path | None:
            return None if root == self.second else read_root(root)

        with mock.patch.object(phase_reservation, "repository_root", fail_recorded_read):
            code, errors = self.claim("2", self.first)
        self.assertEqual(code, 2, errors)
        self.assertIn(f"{self.second}: Git cannot read this path inside the worktree model", errors)

    def test_first_claim_refuses_a_git_read_failure_of_a_separate_checkout(self) -> None:
        with mock.patch.object(phase_reservation, "repository_root", return_value=None):
            errors = self.assert_claim_refused("2", self.second)
        self.assertIn(f"{self.second}: Git cannot read this path inside the worktree model", errors)

    def test_claim_uses_the_model_home_without_a_phase_worktree_file(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
        self.assertEqual(phase_reservation.phase_worktree(directory).root, self.first)

    def test_claim_records_the_first_commit_and_dirty_status(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (self.first / "untracked.txt").write_text("already here\n")
        head = phase_reservation.commit_id(self.first, "HEAD")
        status = subprocess.run(["git", "-C", str(self.first), "status", "--short"], check=True,
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS).stdout
        self.assertEqual(self.claim("1", self.first), (0, ""))
        self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
        self.assertTrue((directory / phase_reservation.BASELINE_FILE).is_file())
        self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(), head + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), status)

    def test_later_claim_keeps_both_first_launch_baselines_after_a_commit(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        head = phase_reservation.commit_id(self.first, "HEAD")
        _ = (self.first / "untracked.txt").write_text("already here\n")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        _ = subprocess.run(["git", "-C", str(self.first), "add", "untracked.txt"], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(self.first), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "later"],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertNotEqual(phase_reservation.commit_id(self.first, "HEAD"), head)
        self.assertEqual(self.claim("1", self.first), (0, ""))
        self.assertTrue((directory / phase_reservation.BASELINE_FILE).is_file())
        self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(), head + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), "?? untracked.txt\n")

    def test_claim_without_reservation_state_still_records_both_baselines(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "ad hoc")
        self.assertEqual(self.claim("ad hoc", self.first), (0, ""))
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertTrue((directory / phase_reservation.BASELINE_FILE).is_file())
        self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(),
                         phase_reservation.commit_id(self.first, "HEAD") + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), "")

    def test_claim_supplies_the_baseline_for_record_active_after_first_touch(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        _ = (self.first / "changed.txt").write_text("first touch\n")
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "",
                                              phase_reservation.Acquisition("r1", "c1",
                                                                           phase_reservation.commit_id(self.first, "HEAD")))
        with mock.patch.object(phase_reservation, "check", return_value=answer) as check, \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                code = phase_reservation.main(["record-active", "--session-dir", str(self.session),
                                               "--phase", "1", "--repo", str(self.first)])
            except SystemExit as error:
                self.fail(f"record-active refused after a successful claim: {error}")
        self.assertEqual(code, 0)
        check.assert_called_once_with(self.first, ["changed.txt"], mock.ANY)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def test_record_active_reports_unmapped_and_sibling_reservations(self) -> None:
        phase, sibling = self.phases({"1": self.first, "2": self.first})
        _ = phase_reservation.enroll(phase.directory, phase.phase, "board_ready")
        _ = phase_reservation.enroll(sibling.directory, sibling.phase, "board_ready")
        changed = "scripts/direct/verify.sh"
        _ = (sibling.directory / phase_reservation.FILES_FILE).write_text("sibling.txt\n")
        path = self.first / changed
        path.parent.mkdir(parents=True)
        _ = path.write_text("first touch\n")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, phase_reservation.LEFT_UNMAPPED)
        args = ["record-active", "--session-dir", str(self.session), "--phase", phase.phase, "--repo", str(self.first)]
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "director"}), \
                mock.patch.object(phase_reservation, "check", return_value=answer) as check:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(phase_reservation.main(args), 0)
            self.assertEqual(output.getvalue(),
                             "phase reservation: the reservation is not mapped to a session: r1\n")

            self.assertTrue(phase_reservation.record_active(sibling.directory, held))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(phase_reservation.main(args), 0)
            self.assertEqual(output.getvalue(),
                             "phase reservation: a sibling phase's reservation holds every changed path; "
                             + "still awaiting first touch\n")
        self.assertEqual(check.call_args_list, [mock.call(self.first, [changed], "director.phase-1")] * 2)
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"],
                         phase_reservation.AWAITING_FIRST_TOUCH)

    def test_claim_reports_unmapped_and_sibling_reservations(self) -> None:
        phase, sibling = self.phases({"1": self.first, "2": self.first})
        _ = phase_reservation.enroll(phase.directory, phase.phase, "board_ready")
        _ = phase_reservation.enroll(sibling.directory, sibling.phase, "board_ready")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, phase_reservation.LEFT_UNMAPPED)
        args = ["claim", "--session-dir", str(self.session), "--phase", phase.phase, "--repo", str(self.first)]
        with mock.patch.object(phase_reservation, "check", return_value=answer):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(phase_reservation.main(args), 0)
            self.assertEqual(output.getvalue(), "phase reservation: the reservation is not mapped to a session: r1\n")
            self.assertTrue(phase_reservation.record_active(sibling.directory, held))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(phase_reservation.main(args), 0)
            self.assertEqual(output.getvalue(),
                             "phase reservation: a sibling phase's reservation holds every file; "
                             + "still awaiting first touch\n")
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"],
                         phase_reservation.AWAITING_FIRST_TOUCH)

    def test_codex_record_active_overrides_an_inherited_session_for_another_phase(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        _ = (self.first / "changed.txt").write_text("first touch\n")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        key = phase_reservation.SESSION_ENVIRONMENT
        args = ["record-active", "--session-dir", str(self.session), "--phase", "1", "--repo", str(self.first)]
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def check(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:2] == ["cargo-berth", "check"]:
                environment = cast(dict[str, str], options["env"])
                self.assertEqual(environment.get(key), "director.phase-1")
                return subprocess.CompletedProcess(command, 0, json.dumps({
                    "status": phase_reservation.CLEAR, "payload": {"data": {"acquisition": held._asdict()}}}), "")
            return original(command, **options)

        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "director", key: "director.phase-2"}), \
                mock.patch.object(subprocess, "run", side_effect=check), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def test_record_active_holds_the_phase_lock_during_the_check_and_write(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        _ = (self.first / "changed.txt").write_text("first touch\n")
        lock_path = directory / (phase_reservation.BASELINE_FILE + ".lock")
        acquisition = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        write_active = phase_reservation._write_active  # pyright: ignore[reportPrivateUsage]

        def assert_locked() -> None:
            with lock_path.open("a") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def check(_root: Path, _scopes: list[str], _session: str) -> phase_reservation.CheckAnswer:
            assert_locked()
            return phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition)

        def write(path: Path, phase: str, owned: phase_reservation.Acquisition) -> None:
            assert_locked()
            write_active(path, phase, owned)

        with mock.patch.object(phase_reservation, "check", side_effect=check) as checked, \
                mock.patch.object(phase_reservation, "_write_active", side_effect=write) as published, \
                mock.patch.object(phase_reservation, "phase_lock", wraps=phase_reservation.phase_lock) as lock, \
                contextlib.redirect_stdout(io.StringIO()):
            code = phase_reservation.main(["record-active", "--session-dir", str(self.session),
                                           "--phase", "1", "--repo", str(self.first)])
        self.assertEqual(code, 0)
        checked.assert_called_once_with(self.first, ["changed.txt"], mock.ANY)
        published.assert_called_once_with(directory, "1", acquisition)
        lock.assert_called_once_with(directory)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def test_record_active_claims_only_the_paths_a_merge_resolved_by_hand(self) -> None:
        def git(*command: str) -> None:
            _ = subprocess.run(["git", "-C", str(self.first), "-c", "user.name=Test",
                                "-c", "user.email=test@example.invalid", *command],
                               check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)

        _ = (self.first / "base.txt").write_text("base\n")
        git("add", "base.txt")
        git("commit", "-q", "-m", "tracked")
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        git("switch", "-q", "-c", "upstream")
        for name in ("plain.txt", "resolved.txt"):
            _ = (self.first / name).write_text("from main\n")
        git("add", "plain.txt", "resolved.txt")
        git("commit", "-q", "-m", "upstream work")
        git("switch", "-q", "reservation-home")
        _ = (self.first / "own.txt").write_text("phase work\n")
        git("add", "own.txt")
        git("commit", "-q", "-m", "phase work")
        git("merge", "-q", "--no-ff", "--no-commit", "upstream")
        _ = (self.first / "resolved.txt").write_text("resolved by hand\n")
        git("add", "resolved.txt")
        git("commit", "-q", "-m", "phase-start merge")
        _ = (self.first / "base.txt").write_text("edited\n")
        _ = (self.first / "untracked.txt").write_text("new\n")
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "",
                                              phase_reservation.Acquisition("r1", "c1",
                                                                           phase_reservation.commit_id(self.first, "HEAD")))
        with mock.patch.object(phase_reservation, "check", return_value=answer) as check, \
                contextlib.redirect_stdout(io.StringIO()):
            code = phase_reservation.main(["record-active", "--session-dir", str(self.session),
                                           "--phase", "1", "--repo", str(self.first)])
        self.assertEqual(code, 0)
        check.assert_called_once_with(self.first, ["resolved.txt", "own.txt", "base.txt", "untracked.txt"],
                                      mock.ANY)

    def test_claim_refuses_a_missing_head_without_publishing_a_baseline(self) -> None:
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def fail_head_read(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command == ["git", "-C", str(self.first), "rev-parse", "--verify", "--quiet", "--end-of-options",
                           "HEAD^{commit}"]:
                return subprocess.CompletedProcess(command, 1, "", "")
            return run(command, **options)

        with mock.patch.object(subprocess, "run", side_effect=fail_head_read):
            code, errors = self.claim("1", self.first)
        self.assertEqual(code, 2)
        self.assertIn(f"phase_reservation: 'HEAD' names no single commit in {self.first}", errors)
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertFalse((directory / phase_reservation.BASELINE_FILE).exists())
        self.assertFalse((directory / phase_reservation.BASELINE_STATUS_FILE).exists())

    def test_claim_refuses_a_failed_status_without_publishing_a_baseline(self) -> None:
        head = phase_reservation.commit_id(self.first, "HEAD")
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def fail_status(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[-2:] == ["status", "--short"]:
                return subprocess.CompletedProcess(command, 128, "", "status unavailable")
            return run(command, **options)

        with mock.patch.object(phase_reservation, "repository_root", return_value=self.first), \
                mock.patch.object(phase_reservation, "commit_id", return_value=head), \
                mock.patch.object(subprocess, "run", side_effect=fail_status):
            code, errors = self.claim("1", self.first)
        self.assertEqual(code, 2)
        self.assertIn("phase_reservation: git status --short failed", errors)
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertFalse((directory / phase_reservation.BASELINE_FILE).exists())
        self.assertFalse((directory / phase_reservation.BASELINE_STATUS_FILE).exists())

    def test_claim_retries_a_separate_checkout_after_status_fails(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        override = directory / phase_reservation.WORKTREE_FILE
        baseline = directory / phase_reservation.BASELINE_FILE
        status = directory / phase_reservation.BASELINE_STATUS_FILE
        _ = (self.second / "separate.txt").write_text("separate checkout\n")
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def fail_status(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[-2:] == ["status", "--short"]:
                return subprocess.CompletedProcess(command, 128, "", "status unavailable")
            return run(command, **options)

        with mock.patch.object(subprocess, "run", side_effect=fail_status):
            code, errors = self.claim("1", self.second)

        self.assertEqual(code, 2, errors)
        self.assertIn("status unavailable", errors)
        self.assertFalse(baseline.exists())
        self.assertFalse(status.exists())
        with mock.patch.object(phase_reservation, "WORKING_DIRECTORY", self.first):
            self.assertEqual(self.claim("1"), (0, ""))
        self.assertEqual(phase_reservation.phase_worktree(directory).root, self.second)
        self.assertEqual(override.read_text(), str(self.second) + "\n")
        self.assertEqual(baseline.read_text(), phase_reservation.commit_id(self.second, "HEAD") + "\n")
        self.assertEqual(status.read_text(), "?? separate.txt\n")

    def test_interleaved_claims_keep_the_first_launch_commit_and_status(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        original = phase_reservation.commit_id(self.first, "HEAD")
        _ = (self.first / "first.txt").write_text("first launch\n")
        first_thread = current_thread()
        second_observed = Event()
        first_finished = Event()
        guard = LauncherHangGuard("interleaved phase claims")
        commit = phase_reservation.commit_id
        publish = atomic_file.write_text_atomic
        acquire = worker_lifecycle.acquire_flock
        claims: list[Future[int]] = []

        def second_claim() -> int:
            try:
                return phase_reservation.main(["claim", "--session-dir", str(self.session),
                                               "--phase", "1", "--repo", str(self.first)])
            finally:
                second_observed.set()

        def read_commit(root: Path, name: str) -> str:
            if current_thread() is not first_thread and name == "HEAD":
                # Without serialization the second claim has also observed an absent baseline.
                second_observed.set()
                guard.event(first_finished)
            return commit(root, name)

        def contend(handle: int | worker_lifecycle.LockFileDescriptor, *, mode: int = fcntl.LOCK_EX,
                    deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
            if current_thread() is not first_thread:
                try:
                    acquire(handle, mode=mode | fcntl.LOCK_NB, deadline=deadline)
                    return
                except BlockingIOError:
                    second_observed.set()
            acquire(handle, mode=mode, deadline=deadline)

        with ThreadPoolExecutor(max_workers=1) as worker:
            def interleave(path: Path, content: str) -> None:
                if current_thread() is first_thread and path.name == phase_reservation.BASELINE_STATUS_FILE:
                    claims.append(worker.submit(second_claim))
                    guard.event(second_observed)
                publish(path, content)

            with guard.protect(), mock.patch.object(phase_reservation, "commit_id", read_commit), \
                    mock.patch.object(phase_reservation, "write_text_atomic", interleave), \
                    mock.patch.object(worker_lifecycle, "acquire_flock", contend):
                try:
                    self.assertEqual(self.claim("1", self.first), (0, ""))
                    (self.first / "first.txt").unlink()
                    _ = (self.first / "second.txt").write_text("worker has edited\n")
                    _ = subprocess.run(["git", "-C", str(self.first), "-c", "user.name=Test",
                                        "-c", "user.email=test@example.invalid", "commit", "-q",
                                        "--allow-empty", "-m", "second launch"], check=True,
                                       capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                finally:
                    first_finished.set()
                self.assertEqual(guard.result(claims[0]), 0)
        self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(), original + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), "?? first.txt\n")

    def test_claim_refuses_to_move_the_phase_copy_to_a_checkout_without_its_baseline(self) -> None:
        phase_repo = self.main.with_name("phase-fixture")
        for command in (
            ["git", "clone", "-q", str(self.main), str(phase_repo)],
            ["git", "-C", str(phase_repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "phase copy baseline"],
        ):
            self.assertEqual(subprocess.run(command, check=True, capture_output=True,
                                            timeout=TEST_HANG_GUARD_SECS).returncode, 0)
        phase_copy = make_fixture_worktree(phase_repo, "reservation", "phase-copy")
        baseline = phase_reservation.commit_id(phase_copy, "HEAD")
        with self.assertRaisesRegex(phase_reservation.StateRefused, "names no single commit"):
            _ = phase_reservation.commit_id(self.first, baseline)
        for phase, home in (("1", self.first), ("2", phase_copy)):
            with self.subTest(home=home):
                row = next(row for row in staff.snapshot().rows if row.kind == "unit")
                self.assertEqual(staff.set_worktree(row.id, staff.PresentWorktree("natedev", home),
                                                   expected=row.worktree).worktree, staff.PresentWorktree("natedev", home))
                self.assertEqual(self.claim(phase, phase_copy), (0, ""))
                directory = phase_reservation.phase_directory(self.session, phase)
                before = {name: (directory / name).read_bytes() for name in
                          (phase_reservation.BASELINE_FILE, phase_reservation.BASELINE_STATUS_FILE)}
                code, errors = self.claim(phase, self.first)
                self.assertEqual(code, 2)
                self.assertIn(f"phase baseline {directory / phase_reservation.BASELINE_FILE} is not a commit", errors)
                if home == phase_copy:
                    self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
                else:
                    self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(phase_copy) + "\n")
                self.assertEqual(phase_reservation.phase_worktree(directory), phase_reservation.KnownPhaseWorktree(phase_copy))
                self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)
                self.assertEqual(phase_reservation.commit_id(
                    phase_copy, (directory / phase_reservation.BASELINE_FILE).read_text().strip()), baseline)

    def test_claim_refuses_a_kept_baseline_missing_from_a_replacement_checkout(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertEqual(self.claim("1", self.second), (0, ""))
        before = {name: (directory / name).read_bytes() for name in
                  (phase_reservation.WORKTREE_FILE, phase_reservation.BASELINE_FILE, phase_reservation.BASELINE_STATUS_FILE)}
        _ = subprocess.run(["git", "-C", str(self.first), "worktree", "remove", str(self.second)],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(self.main), "checkout", "-q", "--orphan", "replacement"],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(self.main), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty",
                            "-m", "replacement"], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        # The old root is gone. The new root contains only the unrelated replacement branch.
        replacement_repo = self.main.with_name("replacement")
        _ = subprocess.run(["git", "clone", "-q", "--single-branch", "--no-local", str(self.main),
                            str(replacement_repo)], check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        replacement = make_fixture_worktree(replacement_repo, "reservation", "replacement")
        with self.assertRaises(phase_reservation.StateRefused):
            _ = phase_reservation.commit_id(replacement, before[phase_reservation.BASELINE_FILE].decode().strip())
        code, errors = self.claim("1", replacement)
        self.assertEqual(code, 2)
        self.assertIn("phase_reservation:", errors)
        self.assertIn(str(directory / phase_reservation.BASELINE_FILE), errors)
        self.assertIn(str(replacement), errors)
        self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)

    def test_claim_refuses_when_the_recorded_model_checkout_and_request_are_missing(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertEqual(self.claim("1", self.second), (0, ""))
        before = {name: (directory / name).read_bytes() for name in
                  (phase_reservation.WORKTREE_FILE, phase_reservation.BASELINE_FILE, phase_reservation.BASELINE_STATUS_FILE)}
        _ = subprocess.run(["git", "-C", str(self.first), "worktree", "remove", str(self.second)],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        missing = self.session.parent / "missing"

        code, errors = self.claim("1", missing)

        self.assertEqual(code, 2)
        self.assertIn(f"{missing}: --repo does not name a Git checkout", errors)
        self.assertIn(f"recorded checkout is {self.second}", errors)
        self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)

    def test_claim_keeps_a_baseline_present_in_a_replacement_checkout(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertEqual(self.claim("1", self.second), (0, ""))
        before = {name: (directory / name).read_bytes() for name in
                  (phase_reservation.BASELINE_FILE, phase_reservation.BASELINE_STATUS_FILE)}
        _ = subprocess.run(["git", "-C", str(self.first), "worktree", "remove", str(self.second)],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.second.mkdir()
        self.assertEqual(self.claim("1", self.first), (0, ""))
        self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
        self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)

    @staticmethod
    def interrupt_worktree_write(path: Path, content: str) -> None:
        if path.name == phase_reservation.WORKTREE_FILE:
            raise OSError("interrupted worktree publication")
        atomic_file.write_text_atomic(path, content)

    def test_claim_retries_a_replacement_after_the_worktree_write_fails(self) -> None:
        clone = self.session.parent / "phase-2-clone"
        self.record_clone("2", clone)
        directory = phase_reservation.phase_directory(self.session, "2")
        worktree_file = directory / phase_reservation.WORKTREE_FILE
        baseline = directory / phase_reservation.BASELINE_FILE
        status = directory / phase_reservation.BASELINE_STATUS_FILE
        _ = (self.second / "replacement.txt").write_text("replacement checkout\n")

        with mock.patch.object(phase_reservation, "write_text_atomic", self.interrupt_worktree_write):
            code, errors = self.claim("2", self.second)

        self.assertEqual(code, 2)
        self.assertIn("interrupted worktree publication", errors)
        self.assertEqual(worktree_file.read_text(), str(clone) + "\n")
        self.assertFalse(baseline.exists())
        self.assertFalse(status.exists())
        self.assertEqual(self.claim("2", self.second), (0, ""))
        self.assertEqual(worktree_file.read_text(), str(self.second) + "\n")
        self.assertEqual(baseline.read_text(), phase_reservation.commit_id(self.second, "HEAD") + "\n")
        self.assertEqual(status.read_text(), "?? replacement.txt\n")

    def test_claim_retries_a_first_model_checkout_after_the_worktree_write_fails(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "unconfigured")
        worktree_file = directory / phase_reservation.WORKTREE_FILE
        baseline = directory / phase_reservation.BASELINE_FILE
        status = directory / phase_reservation.BASELINE_STATUS_FILE

        with mock.patch.object(phase_reservation, "write_text_atomic", self.interrupt_worktree_write):
            code, errors = self.claim("1", self.second)

        self.assertEqual(code, 2)
        self.assertIn("interrupted worktree publication", errors)
        self.assertFalse(worktree_file.exists())
        self.assertFalse(baseline.exists())
        self.assertFalse(status.exists())
        self.assertEqual(self.claim("1", self.second), (0, ""))
        self.assertEqual(worktree_file.read_text(), str(self.second) + "\n")
        self.assertEqual(baseline.read_text(), phase_reservation.commit_id(self.second, "HEAD") + "\n")
        self.assertEqual(status.read_text(), "")

    def test_claim_retries_after_interruption_between_baseline_writes(self) -> None:
        publish = atomic_file.write_text_atomic

        def interrupt(path: Path, content: str) -> None:
            if path.name == phase_reservation.BASELINE_FILE:
                raise OSError("interrupted before commit publication")
            publish(path, content)

        for phase, checkout in (("1", self.first), ("2", self.second)):
            with self.subTest(checkout=checkout):
                directory = phase_reservation.phase_directory(self.session, phase)
                _ = (checkout / "before.txt").write_text("interrupted launch\n")
                with mock.patch.object(phase_reservation, "write_text_atomic", interrupt):
                    code, errors = self.claim(phase, checkout)
                self.assertEqual(code, 2)
                self.assertIn("interrupted", errors)
                self.assertFalse((directory / phase_reservation.BASELINE_FILE).exists())
                if checkout == self.second:
                    self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(checkout) + "\n")
                (checkout / "before.txt").unlink()
                retry_path = f"retry-{phase}.txt"
                _ = (checkout / retry_path).write_text("retry\n")

                self.assertEqual(self.claim(phase, checkout), (0, ""))
                self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(),
                                 phase_reservation.commit_id(checkout, "HEAD") + "\n")
                self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), f"?? {retry_path}\n")

    def test_same_file_in_linked_worktrees_belongs_to_each_worktrees_phase(self) -> None:
        for root in (self.first, self.second):
            (root / "src").mkdir()
        phases = self.phases({"1": self.first / "src", "2": self.second / "src"})
        for root, owner in ((self.first, "1"), (self.second, "2")):
            with self.subTest(root=root):
                result = phase_reservation.attribute(phases, ["scripts/direct/verify.sh"], root)
                if isinstance(result, phase_reservation.NoOpenPhaseHere):
                    self.fail(f"claimed phase missing from {root}")
                self.assertEqual(result.refused, [])
                self.assertEqual({phase.phase: scopes for phase, scopes in result.by_phase.items()},
                                 {owner: ["scripts/direct/verify.sh"]})

    def test_only_open_phase_does_not_own_an_edit_in_another_worktree(self) -> None:
        phase = self.phases({"1": self.first, "2": self.second})[0]
        result = phase_reservation.attribute([phase], ["scripts/direct/verify.sh"], self.second)
        self.assertIsInstance(result, phase_reservation.NoOpenPhaseHere)

    def test_attribution_without_an_edit_root_keeps_the_single_phases_ownership(self) -> None:
        phase = self.phases({"1": self.first, "2": self.second})[0]
        result = phase_reservation.attribute([phase], ["unlisted.rs"])
        if isinstance(result, phase_reservation.NoOpenPhaseHere):
            self.fail("rootless attribution lost the claimed phase")
        self.assertEqual(result.refused, [])
        self.assertEqual({owner.phase: scopes for owner, scopes in result.by_phase.items()},
                         {"1": ["unlisted.rs"]})

    def test_same_worktree_overlap_keeps_the_existing_refusal(self) -> None:
        phases = self.phases({"1": self.first, "2": self.first})
        result = phase_reservation.attribute(phases, ["scripts/direct/verify.sh"], self.first)
        if isinstance(result, phase_reservation.NoOpenPhaseHere):
            self.fail("same-worktree phases were filtered out")
        self.assertEqual(result.by_phase, {})
        self.assertEqual(result.refused, ["scripts/direct/verify.sh"])
        self.assertEqual(phase_reservation.refusal_reason(phases, result.refused),
                         "scripts/direct/verify.sh is in no single open phase's files list (open phases: 1, 2); "
                         + "add each path to exactly one phases/<phase>/files.")

    def test_attribution_follows_the_staff_folder_after_a_move(self) -> None:
        _ = self.phases({"1": self.first, "2": self.second})
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertFalse((directory / phase_reservation.WORKTREE_FILE).exists())
        override = phase_reservation.phase_directory(self.session, "2") / phase_reservation.WORKTREE_FILE
        self.assertEqual(override.read_text(), str(self.second) + "\n")
        row = next(row for row in staff.snapshot().rows if row.kind == "unit")
        destination = self.first.with_name("moved")
        _ = self.first.rename(destination)
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", destination), expected=row.worktree)
        phases = phase_reservation.open_phases(self.session)
        result = phase_reservation.attribute(phases, ["scripts/direct/verify.sh"], destination)
        self.assertIsInstance(result, phase_reservation.Attribution)
        assert isinstance(result, phase_reservation.Attribution)
        self.assertEqual(result.refused, [])
        self.assertEqual([phase.phase for phase in result.by_phase], ["1"])
        self.assertEqual(override.read_text(), str(self.second) + "\n")

    def test_claim_from_a_subfolder_keeps_the_root_after_the_subfolder_is_removed(self) -> None:
        start = self.first / "temporary-start"
        start.mkdir()
        _ = self.phases({"1": start})
        start.rmdir()
        phase = phase_reservation.open_phases(self.session)[0]
        self.assertEqual(phase.worktree, phase_reservation.KnownPhaseWorktree(self.first))
        result = phase_reservation.attribute([phase], ["scripts/direct/verify.sh"], self.first)
        if isinstance(result, phase_reservation.NoOpenPhaseHere):
            self.fail("claim lost its repository root after the start folder was removed")
        self.assertEqual(result.refused, [])
        self.assertEqual({owner.phase: scopes for owner, scopes in result.by_phase.items()},
                         {"1": ["scripts/direct/verify.sh"]})

    def test_held_phase_reader_keeps_the_claimed_worktree(self) -> None:
        _ = self.phases({"1": self.first})
        _ = phase_reservation.enroll(phase_reservation.phase_directory(self.session, "1"), "1", "board_ready")
        phases = phase_reservation.held_phases(self.session)
        self.assertEqual([(phase.phase, phase.worktree) for phase in phases],
                         [("1", phase_reservation.KnownPhaseWorktree(self.first))])


@final
class AcquisitionRecordingTests(unittest.TestCase):
    repo: Path = Path()
    session: Path = Path()
    phases: list[phase_reservation.OpenPhase] = []

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, root)
        self.repo = root / "repo"
        self.repo.mkdir()
        _ = subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        self.session = root / "session"
        self.phases = []
        for name in ("15", "16"):
            directory = phase_reservation.phase_directory(self.session, name)
            directory.mkdir(parents=True)
            _ = phase_reservation.enroll(directory, name, "board_ready")
            self.phases.append(phase_reservation.OpenPhase(
                name, directory, phase_reservation.KnownPhaseWorktree(self.repo)))
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            "director": {"reservation_id": "r1", "coordination_run_id": "c1"},
        }}))

    def test_concurrent_phases_record_the_directors_reservation_only_once(self) -> None:
        acquisition = phase_reservation.Acquisition("r1", "c1", "a" * 40)
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition,
                                                phase_reservation.LEFT_UNMAPPED)
        first_inside = Event()
        release_first = Event()
        second_observed = Event()
        second_wrote = Event()
        guard = LauncherHangGuard("concurrent reservation recording")
        record = phase_reservation._record_active_locked  # pyright: ignore[reportPrivateUsage]
        acquire = worker_lifecycle.acquire_flock

        def record_paused(directory: Path, owned: phase_reservation.Acquisition) -> bool:
            if directory == self.phases[0].directory:
                first_inside.set()
                guard.event(release_first)
            else:
                second_wrote.set()
                second_observed.set()
            return record(directory, owned)

        def contend(handle: int | worker_lifecycle.LockFileDescriptor, *, mode: int = fcntl.LOCK_EX,
                    deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
            if first_inside.is_set():
                try:
                    acquire(handle, mode=mode | fcntl.LOCK_NB, deadline=deadline)
                    return
                except BlockingIOError:
                    second_observed.set()
            acquire(handle, mode=mode, deadline=deadline)

        with guard.protect(), mock.patch.object(phase_reservation, "_record_active_locked", record_paused), \
                mock.patch.object(worker_lifecycle, "acquire_flock", contend), \
                ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(phase_reservation.record_own_acquisition, answer, self.repo,
                                   self.phases, "director", self.phases[0])
            try:
                guard.event(first_inside)
                second = workers.submit(phase_reservation.record_own_acquisition, answer, self.repo,
                                        self.phases, "director", self.phases[1])
                guard.event(second_observed)
                self.assertFalse(second_wrote.is_set())
                self.assertEqual(phase_reservation.read_state(self.phases[1].directory), {
                    "kind": phase_reservation.AWAITING_FIRST_TOUCH, "phase": "16"})
            finally:
                release_first.set()
            self.assertEqual(guard.result(first), acquisition)
            self.assertIsNone(guard.result(second))
        self.assertEqual(phase_reservation.read_state(self.phases[0].directory), {
            "kind": phase_reservation.ACTIVE, "active_phase_reservation": {
                "reservation_id": "r1", "coordination_run_id": "c1", "phase": "15",
                "phase_start_head": "a" * 40}})
        self.assertFalse(second_wrote.is_set())
        self.assertEqual(phase_reservation.read_state(self.phases[1].directory), {
            "kind": phase_reservation.AWAITING_FIRST_TOUCH, "phase": "16"})

    def test_a_mapped_acquisition_takes_only_its_phase_lock(self) -> None:
        acquisition = phase_reservation.Acquisition("r2", "c1", "a" * 40)
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition)
        with mock.patch.object(worker_lifecycle, "acquire_flock") as acquire:
            result = phase_reservation.record_own_acquisition(
                answer, self.repo, self.phases, "director", self.phases[0])
        self.assertEqual([Path(cast(io.TextIOWrapper, each.args[0]).name) for each in acquire.call_args_list],
                         [self.phases[0].directory / (phase_reservation.BASELINE_FILE + ".lock")])
        self.assertEqual(result, acquisition)
        self.assertEqual(phase_reservation.read_state(self.phases[0].directory), {
            "kind": phase_reservation.ACTIVE, "active_phase_reservation": {
                "reservation_id": "r2", "coordination_run_id": "c1", "phase": "15",
                "phase_start_head": "a" * 40}})


@final
class PhaseStateTests(unittest.TestCase):
    session: Path = Path()

    @override
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.session = Path(folder.name)
        isolate_fixture_git(self, self.session)
        record_unit(self, self.session, self.session, "34h")

    def phase_dir(self) -> Path:
        return phase_reservation.phase_directory(self.session, "34h")

    def state(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.phase_dir() / phase_reservation.STATE_FILE).read_text()))

    def run_verb(self, *arguments: str) -> tuple[int, str]:
        errors = io.StringIO()
        with contextlib.chdir(self.session), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            code = phase_reservation.main([*arguments, "--session-dir", str(self.session), "--phase", "34h"])
        return code, errors.getvalue()

    def test_enroll_writes_the_first_state_from_each_board_answer(self) -> None:
        self.assertEqual(self.run_verb("enroll", "--board", "board_ready"), (0, ""))
        self.assertEqual(self.state(), {"kind": "enrolled_awaiting_first_touch", "phase": "34h"})
        self.assertEqual(self.run_verb("enroll", "--board", "unconfigured"), (0, ""))
        self.assertEqual(self.state(), {"kind": "repository_not_enrolled", "phase": "34h"})

    def test_a_held_reservation_is_never_replaced_or_cleared_by_hand(self) -> None:
        phase_reservation._write_state(self.phase_dir(), ACTIVE)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.run_verb("enroll", "--board", "board_ready")[0], 2)
        for status in ("active", "outstanding", ""):
            with self.subTest(status=status), mock.patch.object(phase_reservation, "lifecycle", return_value=status):
                self.assertEqual(self.run_verb("clear")[0], 2)
                self.assertEqual(self.state(), ACTIVE)
        with mock.patch.object(phase_reservation, "lifecycle", return_value="released_without_checkpoint") as board:
            self.assertEqual(self.run_verb("clear"), (0, ""))
        self.assertEqual(board.call_args.args[1], "r1")
        self.assertFalse((self.phase_dir() / phase_reservation.STATE_FILE).exists())
        self.assertFalse((self.phase_dir() / phase_reservation.RELEASED_FILE).exists())

    def test_committed_then_clear_needs_the_released_checkpoint(self) -> None:
        phase_reservation._write_state(self.phase_dir(), ACTIVE)  # pyright: ignore[reportPrivateUsage]
        phase_reservation.committed(self.phase_dir(), "b" * 40)
        pending = cast(dict[str, object], self.state()["checkpoint_release_confirmation_pending"])
        self.assertEqual(pending["checkpoint_commit"], "b" * 40)
        self.assertEqual(pending["reservation_id"], "r1")
        self.assertEqual(self.run_verb("clear", "--released", "c" * 40)[0], 2)
        self.assertEqual(self.run_verb("clear", "--released", "b" * 40), (0, ""))
        self.assertFalse((self.phase_dir() / phase_reservation.STATE_FILE).exists())

    def test_a_pending_record_that_names_no_checkpoint_never_clears_without_one(self) -> None:
        phase_reservation._write_state(self.phase_dir(), {"kind": phase_reservation.PENDING})  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.run_verb("clear")[0], 2)
        self.assertEqual(self.state(), {"kind": phase_reservation.PENDING})

    def test_restore_retries_after_release_marker_removal_was_interrupted(self) -> None:
        _ = self.run_verb("enroll", "--board", "board_ready")
        expected = self.state()
        self.assertEqual(self.run_verb("clear", "--released", "b" * 40), (0, ""))
        marker = self.phase_dir() / phase_reservation.RELEASED_FILE
        self.assertTrue(marker.exists())
        unlink = Path.unlink

        def stop_removal(path: Path, missing_ok: bool = False) -> None:
            if path == marker:
                raise InterruptedError("marker removal stopped")
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", stop_removal), self.assertRaises(InterruptedError):
            _ = phase_reservation.restore(self.phase_dir(), "34h")
        _ = phase_reservation.restore(self.phase_dir(), "34h")
        self.assertEqual(self.state(), expected)
        self.assertFalse(marker.exists())
        self.assertEqual([phase.phase for phase in phase_reservation.open_phases(self.session)], ["34h"])

    def test_a_finished_phase_reopens_with_its_kept_board_answer(self) -> None:
        _ = self.run_verb("enroll", "--board", "board_ready")
        self.assertEqual(self.run_verb("clear"), (0, ""))
        path = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(path.read_text()))
        state["open_phases"] = []
        state["phase"] = {"id": "34h", "status": "completed"}
        _ = path.write_text(json.dumps(state))
        self.assertEqual(phase_reservation.open_phases(self.session), [])
        state["open_phases"] = [{"id": "34h", "status": "active"}]
        _ = path.write_text(json.dumps(state))
        self.assertEqual(phase_reservation.restore(self.phase_dir(), "34h"), "enrolled_awaiting_first_touch")
        self.assertEqual([phase.phase for phase in phase_reservation.open_phases(self.session)], ["34h"])
        # An open phase is left as it is, and a phase never enrolled has nothing to restore.
        self.assertEqual(phase_reservation.restore(self.phase_dir(), "34h"), "")
        self.assertEqual(phase_reservation.restore(phase_reservation.phase_directory(self.session, "9"), "9"), "")


REPAIR_BERTH = r'''#!__PYTHON__
import json, os, sys
with open(os.environ["REPAIR_BERTH_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1] == "check":
    if "--reservation" in sys.argv:
        reservation = sys.argv[sys.argv.index("--reservation") + 1]
        assert reservation == "r2"
        session = os.environ["CARGO_BERTH_SESSION_ID"]
        mapping_path = os.environ["REPAIR_SESSION_MAP"]
        with open(mapping_path) as mapping_file:
            try:
                mapping = json.load(mapping_file)
            except json.JSONDecodeError:
                mapping = {"identities": {}}
        if "REPAIR_SKIP_MAPPING" not in os.environ:
            mapping["identities"][session] = {"reservation_id": reservation, "coordination_run_id": "c1"}
            with open(mapping_path + ".tmp", "w") as mapping_file:
                json.dump(mapping, mapping_file)
            os.replace(mapping_path + ".tmp", mapping_path)
        publication = {"status": "published"}
        message = ""
        if "REPAIR_MAPPING_SYNC_FAILURE" in os.environ:
            message = "The harness session mapping could not be published: fixture mapping sync failure."
            publication = {"status": "unavailable", "diagnostic": "fixture mapping sync failure"}
        print(json.dumps({"status": "clear", "message": message, "payload": {"data": {"acquisition": {
            "kind": "already_held", "reservation_id": reservation, "coordination_run_id": "c1",
            "phase_start_head": os.environ["REPAIR_TARGET_HEAD"],
            "session_mapping_publication": publication}}}}))
        sys.exit(0)
    print(json.dumps({"status": "clear", "payload": {"data": {"acquisition": {
        "reservation_id": "r2", "coordination_run_id": "c2",
        "phase_start_head": os.environ["REPAIR_CLAIM_HEAD"]}}}}))
    sys.exit(0)
if sys.argv[1:] == ["board", "--json"]:
    print(open(os.environ["REPAIR_BOARD"]).read())
    sys.exit(0)
assert sys.argv[1:3] == ["board", "--reservation"]
statuses = json.load(open(os.environ["REPAIR_BOARD"]))
if statuses.get("status") == "board_ready":
    rows = statuses["payload"]["data"]["targets"][0]["reservations"]
    row = next(row for row in rows if row["reservation_id"] == sys.argv[3])
    print(json.dumps({"payload": {"data": {"reservation_id": row["reservation_id"],
        "lifecycle": {"status": row["lifecycle"]["stage"]},
        "race_extent": {"status": "editing", "scopes": row["scopes"]}}}}))
    sys.exit(0)
print(json.dumps({"payload": {"data": {"lifecycle": {"status": statuses.get(sys.argv[3], "released")}}}}))
'''
REPAIR_BOARD_POST = r'''#!__PYTHON__
import json, os, sys
if os.environ.get("REPAIR_POST_FAIL") == "1":
    print("fixture board unavailable", file=sys.stderr)
    sys.exit(1)
with open(os.environ["REPAIR_POST_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
'''
DIRECTOR_SESSION = "director-session"


@final
class PhaseRepairTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    main: Path = Path()
    session: Path = Path()
    directory: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="phase repair "))).resolve()
        isolate_fixture_git(self, self.root)
        model = model_worktree_environment(self.root, self.root / "config")
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object], mock.patch.dict(os.environ, model)))
        self.main = self.root / "rust" / "fixture"
        self.main.mkdir(parents=True)
        _ = subprocess.run(["git", "-C", str(self.main), "init", "-q"], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(self.main), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty", "-m", "base"],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.repo = make_fixture_worktree(self.main, "reservation", "home")
        self.session = self.root / "unit session"
        self.directory = phase_reservation.phase_directory(self.session, "34h")
        self.directory.mkdir(parents=True)
        record_unit(self, self.session, self.repo, "34h")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text("a" * 40 + "\n")
        binary = self.root / "bin"
        binary.mkdir()
        for name, source in (("cargo-berth", REPAIR_BERTH), ("bash", REPAIR_BOARD_POST)):
            script = binary / name
            _ = script.write_text(source.replace("__PYTHON__", sys.executable))
            script.chmod(0o755)
        self.environment = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
                            "CLAUDE_CODE_SESSION_ID": DIRECTOR_SESSION,
                            "REPAIR_BERTH_LOG": str(self.root / "berth.log"),
                            "REPAIR_BOARD": str(self.root / "board.json"),
                            "REPAIR_POST_LOG": str(self.root / "posts.log")}
        self.board({"r1": "active"})
        self.recorder_phases("34h")

    def recorder_phases(self, *phases: str) -> None:
        records = [{"id": phase, "status": "active"} for phase in phases]
        state = cast(dict[str, object], json.loads((self.session / plan_history.STATE_FILENAME).read_text()))
        state["open_phases"] = records
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps(state))

    def test_a_checkpoint_released_phase_cannot_restore_a_live_mapping(self) -> None:
        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        _ = phase_reservation.record_active(self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40))
        phase_reservation.committed(self.directory, "b" * 40)
        self.assertTrue(phase_reservation.clear(self.directory, "b" * 40))
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        before = self.record_bytes()
        result = self.repair()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("checkpoint released its reservation", result.stderr)
        self.assertEqual(self.record_bytes(), before)
        self.assertFalse((self.root / "berth.log").exists())
        self.assertFalse((self.root / "posts.log").exists())

    def test_a_finished_phase_cannot_restore_a_live_mapped_reservation(self) -> None:
        self.recorder_phases()
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        result = self.repair()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("finished", result.stderr)
        command = shlex.split(result.stderr.splitlines()[-1])
        self.assertEqual(command, ["python3", str(Path(phase_reservation.__file__).with_name("progress_history.py")),
                                   "start-phase", "--session-dir", str(self.session), "--phase-id", "34h",
                                   "--phase-title", "34h"])
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), [phase_reservation.BASELINE_FILE])
        self.assertFalse((self.root / "berth.log").exists())
        self.assertFalse((self.root / "posts.log").exists())

    def board(self, statuses: dict[str, str]) -> None:
        _ = (self.root / "board.json").write_text(json.dumps(statuses))

    def map_sessions(self, sessions: dict[str, str]) -> None:
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir(exist_ok=True)
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            session: {"reservation_id": reservation, "coordination_run_id": "c1"}
            for session, reservation in sessions.items()}}))

    def repair(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.run_verb("repair", *arguments)

    def named_repair_in_process(self, checkout: Path | None = None, *, target: str = "r2") -> subprocess.CompletedProcess[str]:
        arguments = ["repair", "--session-dir", str(self.session), "--phase", "34h",
                     "--repo", str(checkout or self.repo), "--to", target]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            status = phase_reservation.main(arguments)
        return subprocess.CompletedProcess(arguments, status, stdout.getvalue(), stderr.getvalue())

    def run_verb(self, verb: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, phase_reservation.__file__, verb, "--session-dir",
                               str(self.session), "--phase", "34h", "--repo", str(self.repo), *arguments],
                              env=self.environment, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def state(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.directory / phase_reservation.STATE_FILE).read_text()))

    def assert_reopen_refusal(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 2, result.stderr)
        commands = result.stderr.splitlines()[-2:]
        script = str(Path(phase_reservation.__file__).resolve())
        common = ["--session-dir", str(self.session), "--phase", "34h"]
        self.assertEqual([shlex.split(command) for command in commands], [
            ["python3", script, "enroll", *common, "--board", "board_ready"],
            ["python3", script, "claim", *common, "--repo", str(self.repo)]])
        self.assertEqual(self.record_files(), [phase_reservation.BASELINE_FILE])
        self.assertFalse((self.root / "posts.log").exists())

    def record_bytes(self) -> dict[str, bytes]:
        """The phase directory's file contents apart from the phase lock."""
        return {name: (self.directory / name).read_bytes() for name in self.record_files()}

    def record_files(self) -> list[str]:
        """The phase directory's files apart from the phase lock, which any state read may create."""
        return sorted(path.name for path in self.directory.iterdir() if path.name != phase_reservation.BASELINE_FILE + ".lock")

    def named_repair_board(self, *, status: str = "active", run: str = "c1",
                           holder: Path | None = None, target_head: str = "a" * 40) -> None:
        # The partial launcher tree imports this module without the board test helpers.
        from scripts.lib.test_berth_board import envelope as board_envelope, snapshot as board_snapshot

        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        self.assertTrue(phase_reservation.record_active(
            self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40)))
        _ = (self.directory / phase_reservation.FILES_FILE).write_text("./new.rs\nmodule/\nmodule/nested/file.rs\n")
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        self.environment["REPAIR_SESSION_MAP"] = str(ledger / phase_reservation.SESSION_MAP_FILE)
        self.environment["REPAIR_TARGET_HEAD"] = target_head
        envelope = board_envelope(populated=False)
        envelope["status"] = "board_ready"
        data = cast(dict[str, object], cast(dict[str, object], envelope["payload"])["data"])
        rows: list[dict[str, object]] = []
        for reservation, lifecycle, root in (("r1", "active", self.repo), ("r2", status, holder or self.repo)):
            row = board_snapshot(reservation, lifecycle={"stage": lifecycle})
            cast(dict[str, object], row["holder"])["worktree_root"] = str(root)
            row["scopes"] = ([{"kind": "file", "path": "old.rs"}] if reservation == "r1" else
                             [{"kind": "file", "path": "new.rs"}, {"kind": "tree", "path": "module"}])
            rows.append(row)
        data["targets"] = [{"reservations": rows}]
        _ = (self.root / "board.json").write_text(json.dumps(envelope))
        journal = ledger / phase_reservation.JOURNAL_FILE
        _ = journal.write_text("".join(json.dumps({"op": "claim", "reservation_id": reservation,
                                                  "actor": {"run": owner}}) + "\n"
                                       for reservation, owner in (("r1", "c1"), ("r2", run))))

    def assert_named_repair_refused(self, reason: str, *, target: str = "r2",
                                   arguments: tuple[str, ...] = ()) -> None:
        before = self.record_bytes()
        result = self.repair("--to", target, *arguments)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.record_bytes(), before)
        self.assertFalse((self.root / "posts.log").exists())

    def claim_real_repair_target(self, checkout: Path) -> phase_reservation.Acquisition:
        if shutil.which("cargo-berth") is None:
            self.skipTest("cargo-berth is not on PATH")
        self.environment["PATH"] = os.environ.get("PATH", os.defpath)
        _ = self.environment.pop("CARGO_BERTH_RUN", None)
        trunk = subprocess.check_output(
            ["git", "branch", "--show-current"], cwd=self.main, text=True,
            timeout=TEST_HANG_GUARD_SECS).strip()
        for worktree in {self.main, self.repo, checkout}:
            configuration = worktree / ".claude/config/berth.toml"
            configuration.parent.mkdir(parents=True)
            _ = configuration.write_text(f'trunk = "{trunk}"\n')
        session = phase_reservation.phase_session_id(DIRECTOR_SESSION, "34h")

        def berth(root: Path, session_id: str, *arguments: str) -> dict[str, object]:
            result = subprocess.run(
                ["cargo-berth", *arguments, "--json"], cwd=root,
                env={**self.environment, phase_reservation.SESSION_ENVIRONMENT: session_id},
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            envelope = cast(dict[str, object], json.loads(result.stdout))
            return cast(dict[str, object], cast(dict[str, object], envelope["payload"])["data"])

        _ = berth(self.main, "", "init")
        source = berth(self.repo, session, "claim", "file:old.rs")
        run = cast(str, source["coordination_run_id"])
        target = berth(checkout, "repair-worker", "claim", "--run", run, "file:new.rs")
        head = phase_reservation.commit_id(self.repo, "HEAD")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(head + "\n")
        _ = (self.directory / phase_reservation.FILES_FILE).write_text("new.rs\n")
        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        self.assertTrue(phase_reservation.record_active(
            self.directory, phase_reservation.Acquisition(cast(str, source["reservation_id"]), run, head)))
        return phase_reservation.Acquisition(cast(str, target["reservation_id"]), run, head)

    def test_repair_to_rebinds_a_reservation_claimed_by_another_session_in_the_run(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        target = self.claim_real_repair_target(checkout)
        result = self.repair("--to", target.reservation_id, "--repo", str(checkout))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = (target.reservation_id, target.coordination_run_id)
        session = phase_reservation.phase_session_id(DIRECTOR_SESSION, "34h")
        self.assertEqual(phase_reservation.session_reservation(checkout, session), expected)
        self.assertEqual(phase_reservation.session_reservation(checkout, "repair-worker"), expected)
        self.assertEqual(phase_reservation.phase_worktree(self.directory).root, checkout)

    def test_repair_to_switches_to_an_active_reservation_and_keeps_the_old_row(self) -> None:
        self.named_repair_board()
        board = self.root / "board.json"
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        before = {path: path.read_bytes() for path in
                  (board, ledger / phase_reservation.JOURNAL_FILE)}
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        entry = state.pop(phase_reservation.SWITCH_LOG_ENTRY)
        self.assertEqual(state, {"kind": "active", "active_phase_reservation": {
            "reservation_id": "r2", "coordination_run_id": "c1", "phase": "34h", "phase_start_head": "a" * 40,
            "scopes": [{"kind": "file", "path": "new.rs"}, {"kind": "tree", "path": "module"}]}})
        lines = (self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines()
        self.assertEqual(lines, [entry])
        self.assertIn("old_reservation_id=r1", lines[0])
        self.assertIn("new_reservation_id=r2", lines[0])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertFalse((self.root / "posts.log").exists())
        self.assertEqual(self.repair("--to", "r2").returncode, 0)
        self.assertEqual((self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines(), lines)

    def test_repair_to_moves_from_home_to_a_model_worktree_and_keeps_the_baseline(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        baseline = self.directory / phase_reservation.BASELINE_FILE
        status = self.directory / phase_reservation.BASELINE_STATUS_FILE
        _ = baseline.write_text(phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        _ = status.write_text("?? first.txt\n")
        before = (baseline.read_bytes(), status.read_bytes())
        worktree = self.directory / phase_reservation.WORKTREE_FILE
        self.assertFalse(worktree.exists())

        result = self.repair("--to", "r2", "--repo", str(checkout))

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("changed reservation r1 to r2", result.stdout)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")
        self.assertEqual(worktree.read_text(), str(checkout) + "\n")
        self.assertEqual(phase_reservation.phase_worktree(self.directory).root, checkout)
        self.assertEqual((baseline.read_bytes(), status.read_bytes()), before)

    def test_repair_to_refuses_a_model_worktree_for_another_unit(self) -> None:
        checkout = make_fixture_worktree(self.main, "another-unit", "p2")
        self.named_repair_board(holder=checkout)
        self.assert_named_repair_refused("the checkout is for unit 'another-unit'",
                                         arguments=("--repo", str(checkout)))
        self.assertFalse((self.root / "berth.log").exists())

    def test_repair_to_refuses_a_git_checkout_outside_the_model(self) -> None:
        self.named_repair_board(holder=self.main)
        self.assert_named_repair_refused("the checkout is not at", arguments=("--repo", str(self.main)))
        self.assertFalse((self.root / "berth.log").exists())

    def test_repair_to_refuses_an_invalid_retained_baseline_before_mapping(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        session = DIRECTOR_SESSION + ".phase-34h"
        self.assert_named_repair_refused("is not a commit in", arguments=("--repo", str(checkout)))
        self.assertEqual(phase_reservation.session_reservation(checkout, session), ("r1", "c1"))

    def test_repair_to_retries_the_override_after_the_record_is_written(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        worktree = self.directory / phase_reservation.WORKTREE_FILE
        baseline = self.directory / phase_reservation.BASELINE_FILE
        baseline.unlink()
        _ = (checkout / "new.txt").write_text("new checkout\n")

        with mock.patch.object(phase_reservation, "write_text_atomic", WorktreeAttributionTests.interrupt_worktree_write):
            failure = self.named_repair_in_process(checkout)

        self.assertEqual(failure.returncode, 1, failure.stderr)
        self.assertEqual(failure.stdout, "")
        self.assertIn("record names r2", failure.stderr)
        self.assertIn("interrupted worktree publication", failure.stderr)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")
        self.assertFalse(worktree.exists())
        retry = phase_reservation.repair_command(self.session, "34h", checkout) + " --to r2"
        self.assertEqual(failure.stderr.splitlines()[-1], retry)
        record = self.directory / phase_reservation.STATE_FILE
        record_stat = record.stat()

        result = subprocess.run(shlex.split(retry), env=self.environment, capture_output=True,
                                text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(worktree.read_text(), str(checkout) + "\n")
        self.assertEqual(baseline.read_text(), phase_reservation.commit_id(checkout, "HEAD") + "\n")
        self.assertEqual((self.directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), "?? new.txt\n")
        self.assertEqual(record.stat().st_ino, record_stat.st_ino)
        self.assertEqual(len((self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines()), 1)

    def test_repair_to_leaves_the_completed_record_and_override_unchanged(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(
            phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        result = self.repair("--to", "r2", "--repo", str(checkout))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before = self.record_bytes()

        with mock.patch.object(phase_reservation, "write_text_atomic") as write_text, \
                mock.patch.object(phase_reservation, "write_bytes_atomic") as write_bytes, \
                mock.patch.object(phase_reservation, "_map_repair_target") as map_target:
            result = self.named_repair_in_process(checkout)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("reservation r2 already recorded", result.stdout)
        self.assertEqual(self.record_bytes(), before)
        write_text.assert_not_called()
        write_bytes.assert_not_called()
        map_target.assert_not_called()

    def test_repair_to_blocks_edits_and_checkpoints_until_the_checkout_move_completes(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        head = phase_reservation.commit_id(self.repo, "HEAD")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(head + "\n")
        hook = Path(__file__).resolve().parents[1] / "hooks" / "pre-tool-use-berth.py"
        decide = cast(Callable[[str], int], runpy.run_path(str(hook))["decide"])
        retry = phase_reservation.repair_command(self.session, "34h", checkout) + " --to r2"
        session = DIRECTOR_SESSION + ".phase-34h"
        self.environment["UNIT_RUN_DIR"] = str(self.session)
        pending = self.directory / phase_reservation.PENDING_CHECKOUT_MOVE_FILE
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def check_pending_before_mapping(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:2] == ["cargo-berth", "check"]:
                self.assertTrue(pending.is_file())
            return run(command, **options)

        with mock.patch.object(subprocess, "run", side_effect=check_pending_before_mapping), \
                mock.patch.object(phase_reservation, "write_text_atomic", WorktreeAttributionTests.interrupt_worktree_write):
            failure = self.named_repair_in_process(checkout)
        self.assertEqual(failure.returncode, 1, failure.stderr)
        self.assertEqual(failure.stderr.splitlines()[-1], retry)
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r2", "c1"))
        before = self.record_bytes()
        berth_log = self.root / "berth.log"
        calls = berth_log.read_bytes()

        with mock.patch.dict(os.environ, self.environment):
            for root in (self.repo, checkout):
                with self.subTest(root=root):
                    payload = json.dumps({"tool_name": "apply_patch", "cwd": str(root), "tool_input": {
                        "command": "*** Begin Patch\n*** Add File: new.rs\n+edit\n*** End Patch\n"}})
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(decide(payload), 0)
                    reply = cast(dict[str, dict[str, str]], json.loads(output.getvalue() or "{}"))
                    decision = reply.get("hookSpecificOutput", {})
                    self.assertEqual(decision.get("permissionDecision"), "deny")
                    self.assertIn(retry, decision["permissionDecisionReason"])
            with self.assertRaisesRegex(phase_reservation.StateRefused, "checkout move is pending") as committed:
                phase_reservation.committed(self.directory, head)
            self.assertIn(retry, str(committed.exception))
            with self.assertRaises(phase_reservation.StateRefused) as cleared:
                _ = phase_reservation.clear(self.directory, head, self.repo)
            self.assertIn(retry, str(cleared.exception))
            with self.assertRaises(phase_reservation.StateRefused) as released:
                _ = phase_reservation.release_held(self.directory, "fixture-ticket", head)
            self.assertIn(retry, str(released.exception))

        self.assertEqual(self.record_bytes(), before)
        self.assertEqual(berth_log.read_bytes(), calls)
        result = self.repair("--to", "r2", "--repo", str(checkout))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(pending.exists())
        phase_reservation.committed(self.directory, head)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)

    def test_repair_to_requires_directory_sync_when_every_file_is_already_visible(self) -> None:
        self.named_repair_board()
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before = self.record_bytes()
        retry = phase_reservation.repair_command(self.session, "34h", self.repo) + " --to r2"

        with mock.patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture sync failure")):
            failure = self.named_repair_in_process()

        self.assertEqual(failure.returncode, 1, failure.stdout + failure.stderr)
        self.assertEqual(failure.stdout, "")
        self.assertIn("directory sync failed", failure.stderr)
        self.assertEqual(failure.stderr.splitlines()[-1], retry)
        self.assertEqual(self.record_bytes(), before)

        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("already recorded", result.stdout)
        self.assertEqual(self.record_bytes(), before)

    def test_repair_to_reads_fresh_status_without_optional_locks_after_target_validation(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(status="outstanding", holder=checkout)
        (self.directory / phase_reservation.BASELINE_FILE).unlink()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        commands: list[list[str]] = []

        def observe_status(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[-2:] == ["status", "--short"]:
                commands.append(command)
            return run(command, **options)

        with mock.patch.object(subprocess, "run", side_effect=observe_status):
            failure = self.named_repair_in_process(checkout)
            self.assertEqual(failure.returncode, 2, failure.stdout + failure.stderr)
            self.assertIn("reservation 'r2' is not active", failure.stderr)
            self.assertEqual(commands, [])
            board = self.root / "board.json"
            _ = board.write_text(board.read_text().replace('"stage": "outstanding"', '"stage": "active"'))
            result = self.named_repair_in_process(checkout)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(commands, [["git", "-C", str(checkout), "--no-optional-locks", "status", "--short"]])

    def test_repair_to_makes_no_release_call(self) -> None:
        self.named_repair_board()
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [cast(list[str], json.loads(line)) for line in
                 (self.root / "berth.log").read_text().splitlines()]
        self.assertEqual(calls, [
            ["board", "--json"], ["board", "--reservation", "r2", "--json"],
            ["check", "--reservation", "r2", "--rebind-run", "c1", "--path", "file:new.rs", "--json"]])

    def test_repair_to_records_the_targets_start_commit_and_scopes(self) -> None:
        self.named_repair_board(target_head="b" * 40)
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        active = cast(dict[str, object], self.state()["active_phase_reservation"])
        self.assertEqual(active["phase_start_head"], "b" * 40)
        self.assertEqual(active["scopes"], [{"kind": "file", "path": "new.rs"},
                                            {"kind": "tree", "path": "module"}])

    def test_repair_to_republishes_the_mapping_used_by_the_edit_hook(self) -> None:
        self.named_repair_board()
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before = self.state()
        with mock.patch.dict(os.environ, self.environment):
            phases = phase_reservation.open_phases(self.session)
            answer = phase_reservation.check_phase_edit(self.repo, ["new.rs"], DIRECTOR_SESSION, phases[0], phases)
        self.assertEqual(answer.status, phase_reservation.CLEAR)
        self.assertEqual(answer.acquisition.reservation_id if answer.acquisition else "", "r2")
        self.assertEqual(self.state(), before)

    def test_repair_to_refuses_when_the_mapping_does_not_name_the_target(self) -> None:
        self.named_repair_board()
        self.environment["REPAIR_SKIP_MAPPING"] = "1"
        self.assert_named_repair_refused("could not map the phase session")
        self.environment["REPAIR_MAPPING_SYNC_FAILURE"] = "1"
        self.assert_named_repair_refused("could not map the phase session")

    def test_repair_to_rebuilds_a_malformed_mapping_after_a_completed_repair(self) -> None:
        target, run, _head = self.claim_real_repair_target(self.repo)
        completed = self.repair("--to", target)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        before = self.record_bytes()
        pending = self.directory / phase_reservation.PENDING_CHECKOUT_MOVE_FILE
        session = DIRECTOR_SESSION + ".phase-34h"
        mapping = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
        _ = mapping.write_text("{")
        parse_answer = phase_reservation.parse_answer

        def withhold_confirmation(stdout: str) -> phase_reservation.CheckAnswer:
            answer = parse_answer(stdout)
            self.assertEqual(answer.session_mapping, "published", answer.message)
            return answer._replace(session_mapping="unavailable", message="fixture mapping sync failure")

        with mock.patch.object(phase_reservation, "parse_answer", side_effect=withhold_confirmation):
            unconfirmed = self.named_repair_in_process(target=target)
        self.assertEqual(unconfirmed.returncode, 1, unconfirmed.stdout + unconfirmed.stderr)
        self.assertIn("fixture mapping sync failure", unconfirmed.stderr)
        self.assertTrue(pending.is_file())
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), (target, run))

        restored = self.repair("--to", target)
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), (target, run))
        self.assertEqual(self.record_bytes(), before)

    def test_repair_to_rebuilds_an_unreadable_index_with_a_matching_entry(self) -> None:
        target, run, _head = self.claim_real_repair_target(self.repo)
        completed = self.repair("--to", target)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        before = self.record_bytes()
        session = phase_reservation.phase_session_id(DIRECTOR_SESSION, "34h")
        mapping = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
        index = cast(dict[str, object], json.loads(mapping.read_text()))
        owned = cast(dict[str, object], index["owned_reservations"])
        owned["unrelated-session"] = {"invalid-reservation-id": run}
        _ = mapping.write_text(json.dumps(index))
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), (target, run))

        restored = self.repair("--to", target)
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        self.assertNotIn("unrelated-session", mapping.read_text())
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), (target, run))
        self.assertEqual(self.record_bytes(), before)

    def test_repair_to_clears_the_pending_move_when_the_target_releases_during_check(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(
            phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        session = DIRECTOR_SESSION + ".phase-34h"
        pending = self.directory / phase_reservation.PENDING_CHECKOUT_MOVE_FILE
        before = self.record_bytes()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def release_target(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["cargo-berth", "check", "--reservation"]:
                self.assertTrue(pending.is_file())
                self.board({"r1": "active", "r2": "released"})
                return subprocess.CompletedProcess(
                    command, 1, '{"status":"blocked","message":"reservation r2 is no longer active"}', "")
            return run(command, **options)

        with mock.patch.object(subprocess, "run", side_effect=release_target):
            refusal = self.named_repair_in_process(checkout)

        self.assertFalse(pending.exists())
        self.assertEqual(refusal.returncode, 2, refusal.stderr)
        self.assertEqual(refusal.stdout, "")
        self.assertIn("record unchanged", refusal.stderr)
        self.assertEqual(self.record_bytes(), before)
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r1", "c1"))
        self.assertEqual(phase_reservation.phase_worktree(self.directory).root, self.repo)

    def test_repair_to_requires_mapping_confirmation_before_finishing_a_pending_move(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(
            phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        with mock.patch.object(phase_reservation, "write_text_atomic", WorktreeAttributionTests.interrupt_worktree_write):
            failure = self.named_repair_in_process(checkout)
        self.assertIn("interrupted worktree publication", failure.stderr)

        session = DIRECTOR_SESSION + ".phase-34h"
        pending = self.directory / phase_reservation.PENDING_CHECKOUT_MOVE_FILE
        for current in (self.repo, checkout):
            with self.subTest(current=current):
                self.map_sessions({})
                self.environment["REPAIR_MAPPING_SYNC_FAILURE"] = "1"
                retry = phase_reservation.repair_command(self.session, "34h", checkout) + " --to r2"
                first_failure = self.named_repair_in_process(checkout)
                before = self.record_bytes()
                self.assertTrue(pending.is_file())
                second_failure = self.named_repair_in_process(checkout)
                for failure in (first_failure, second_failure):
                    self.assertEqual(failure.returncode, 1, failure.stdout + failure.stderr)
                    self.assertIn("fixture mapping sync failure", failure.stderr)
                    self.assertEqual(failure.stderr.splitlines()[-1], retry)
                self.assertEqual(self.record_bytes(), before)
                self.assertEqual(phase_reservation.phase_worktree(self.directory).root, current)
                self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r2", "c1"))

                del self.environment["REPAIR_MAPPING_SYNC_FAILURE"]
                result = self.named_repair_in_process(checkout)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(phase_reservation.phase_worktree(self.directory).root, checkout)
                self.assertFalse(pending.exists())

    def test_repair_to_clears_the_pending_move_when_a_refusal_leaves_no_mapping(self) -> None:
        checkout = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=checkout)
        self.map_sessions({})
        head = phase_reservation.commit_id(self.repo, "HEAD")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(head + "\n")
        session = DIRECTOR_SESSION + ".phase-34h"
        pending = self.directory / phase_reservation.PENDING_CHECKOUT_MOVE_FILE
        before = self.record_bytes()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        mapping_readable = False

        def release_target(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["cargo-berth", "check", "--reservation"]:
                self.assertTrue(pending.is_file())
                if not mapping_readable:
                    _ = Path(self.environment["REPAIR_SESSION_MAP"]).write_text("{")
                    return subprocess.CompletedProcess(command, 1, '{"status":"blocked"}', "")
                self.board({"r1": "active", "r2": "released"})
                return subprocess.CompletedProcess(
                    command, 2, '{"status":"invalid_input","message":"reservation r2 is no longer active"}', "")
            return run(command, **options)

        with mock.patch.object(subprocess, "run", side_effect=release_target):
            uncertain = self.named_repair_in_process(checkout)
            self.assertEqual(uncertain.returncode, 1, uncertain.stderr)
            self.assertTrue(pending.is_file())
            self.map_sessions({})
            mapping_readable = True
            refusal = self.named_repair_in_process(checkout)

        self.assertFalse(pending.exists())
        self.assertEqual(refusal.returncode, 2, refusal.stderr)
        self.assertEqual(refusal.stdout, "")
        self.assertIn("record unchanged", refusal.stderr)
        self.assertEqual(self.record_bytes(), before)
        self.assertIsNone(phase_reservation.session_reservation(self.repo, session))
        self.assertEqual(phase_reservation.phase_worktree(self.directory).root, self.repo)
        phase_reservation.committed(self.directory, head)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)

    def test_repair_to_reports_a_visible_record_after_directory_sync_fails(self) -> None:
        self.named_repair_board()
        with mock.patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture sync failure")):
            failure = self.named_repair_in_process()
        self.assertEqual(failure.returncode, 1)
        self.assertIn("record names r2", failure.stderr)
        self.assertIn("directory sync failed", failure.stderr)
        self.assertIn("fixture sync failure", failure.stderr)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")
        log = self.directory / phase_reservation.REPAIRS_FILE
        self.assertEqual(len(log.read_text().splitlines()), 1)
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(log.read_text().splitlines()), 1)

    def test_repair_to_refuses_the_first_uncovered_phase_path(self) -> None:
        self.named_repair_board()
        session = DIRECTOR_SESSION + ".phase-34h"
        for path in ("unreserved.rs", "modules/file.rs", "new.rs/"):
            with self.subTest(path=path):
                _ = (self.directory / phase_reservation.FILES_FILE).write_text(
                    f"new.rs\nmodule/\n{path}\nother.rs\n")
                self.assert_named_repair_refused(f"reservation r2 does not cover {path!r}")
                self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r1", "c1"))

    def test_repair_to_reports_a_mapped_target_after_replace_fails(self) -> None:
        self.named_repair_board()
        record = self.directory / phase_reservation.STATE_FILE
        before = record.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("fixture replace failure")):
            failure = self.named_repair_in_process()
        self.assertEqual(record.read_bytes(), before)
        session = DIRECTOR_SESSION + ".phase-34h"
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r2", "c1"))
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn("session maps to r2", failure.stderr)
        self.assertIn("record still names r1", failure.stderr)
        self.assertIn("fixture replace failure", failure.stderr)
        command = phase_reservation.repair_command(self.session, "34h", self.repo)
        self.assertEqual(failure.stderr.splitlines()[-1], command + " --to r2")
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")

    def test_repair_to_logs_one_switch_after_a_failed_replace(self) -> None:
        self.named_repair_board()
        log = self.directory / phase_reservation.REPAIRS_FILE
        with mock.patch.object(os, "replace", side_effect=OSError("fixture replace failure")):
            failure = self.named_repair_in_process()
        self.assertNotEqual(failure.returncode, 0)
        self.assertFalse(log.exists())
        for _attempt in range(2):
            result = self.repair("--to", "r2")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("old_reservation_id=r1 new_reservation_id=r2", lines[0])

    def test_repair_to_reports_a_visible_mapping_after_mapping_sync_fails(self) -> None:
        self.named_repair_board()
        before = self.record_bytes()
        self.environment["REPAIR_MAPPING_SYNC_FAILURE"] = "1"
        failure = self.repair("--to", "r2")
        self.assertEqual(failure.returncode, 1, failure.stdout + failure.stderr)
        self.assertEqual(self.record_bytes(), before)
        session = DIRECTOR_SESSION + ".phase-34h"
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r2", "c1"))
        self.assertIn("session maps to r2", failure.stderr)
        self.assertIn("record still names r1", failure.stderr)
        self.assertIn("fixture mapping sync failure", failure.stderr)
        command = phase_reservation.repair_command(self.session, "34h", self.repo)
        self.assertEqual(failure.stderr.splitlines()[-1], command + " --to r2")
        del self.environment["REPAIR_MAPPING_SYNC_FAILURE"]
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")

    def test_repair_to_reports_a_visible_mapping_without_berth_confirmation(self) -> None:
        self.named_repair_board()
        before = self.record_bytes()
        session = DIRECTOR_SESSION + ".phase-34h"
        retry = phase_reservation.repair_command(self.session, "34h", self.repo) + " --to r2"
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        for reply, detail in (("timeout", "cargo-berth check did not answer"),
                              ("", "cargo-berth printed no JSON envelope"),
                              ('{"status":"blocked","message":"fixture blocked check"}', "fixture blocked check")):
            with self.subTest(reply=reply):
                self.map_sessions({session: "r1"})

                def discard_check_confirmation(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    result = run(command, **options)
                    if command[:2] != ["cargo-berth", "check"]:
                        return result
                    if reply == "timeout":
                        raise subprocess.TimeoutExpired(command, phase_reservation.CHECK_TIMEOUT_SECONDS)
                    return subprocess.CompletedProcess(command, 1, reply, "")

                with mock.patch.object(subprocess, "run", side_effect=discard_check_confirmation):
                    failure = self.named_repair_in_process()
                self.assertEqual(self.record_bytes(), before)
                self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r2", "c1"))
                self.assertEqual(failure.returncode, 1, failure.stderr)
                self.assertIn("session maps to r2", failure.stderr)
                self.assertIn("record still names r1", failure.stderr)
                self.assertIn(detail, failure.stderr)
                self.assertEqual(failure.stderr.splitlines()[-1], retry)

        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")

    def test_repair_to_refuses_a_missing_or_empty_phase_files_list(self) -> None:
        self.named_repair_board()
        files = self.directory / phase_reservation.FILES_FILE
        files.unlink()
        session = DIRECTOR_SESSION + ".phase-34h"
        self.assert_named_repair_refused("phase 34h has no paths in its files list")
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r1", "c1"))
        _ = files.write_text("\n  \n")
        self.assert_named_repair_refused("phase 34h has no paths in its files list")
        self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r1", "c1"))

    def test_repair_to_retries_a_failed_log_write_without_duplicates(self) -> None:
        self.named_repair_board()
        log = self.directory / phase_reservation.REPAIRS_FILE
        log.mkdir()
        failure = self.repair("--to", "r2")
        self.assertEqual(failure.returncode, 1, failure.stdout + failure.stderr)
        self.assertIn("record names r2", failure.stderr)
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")
        log.rmdir()
        for _attempt in range(2):
            result = self.repair("--to", "r2")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("old_reservation_id=r1 new_reservation_id=r2", lines[0])

    def test_repair_to_refuses_an_inactive_or_absent_reservation(self) -> None:
        self.named_repair_board(status="outstanding")
        self.assert_named_repair_refused("reservation 'r2' is not active")
        self.assert_named_repair_refused("reservation 'r3' is not active", target="r3")

    def test_repair_to_refuses_a_reservation_for_another_run(self) -> None:
        self.named_repair_board(run="c2")
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r2"})
        self.assert_named_repair_refused("r2 belongs to another coordination run")

    def test_repair_to_refuses_a_reservation_for_another_worktree(self) -> None:
        other = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=other)
        self.assert_named_repair_refused("r2 belongs to another worktree")
        checkout = make_fixture_worktree(self.main, "reservation", "p3")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(
            phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        self.assert_named_repair_refused("r2 belongs to another worktree", arguments=("--repo", str(checkout)))

    def test_repair_to_refuses_unreadable_board_facts(self) -> None:
        self.named_repair_board()
        _ = (self.root / "board.json").write_text("not JSON")
        self.assert_named_repair_refused("reservation board is unreadable")

    def test_repair_to_refuses_when_the_board_cannot_prove_the_run(self) -> None:
        self.named_repair_board()
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        (ledger / "journal.ndjson").unlink()
        self.assert_named_repair_refused("reservation board is unreadable")

    def test_repair_to_preserves_pending_release(self) -> None:
        self.named_repair_board()
        phase_reservation.committed(self.directory, "b" * 40)
        self.assert_named_repair_refused("checkpoint release confirmation is pending")

    def test_a_lost_record_is_restored_from_the_live_phase_mapping_and_logged(self) -> None:
        source = DIRECTOR_SESSION + ".phase-34h"
        self.map_sessions({source: "r1", DIRECTOR_SESSION: "unrelated"})
        result = self.repair()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state(), ACTIVE)
        self.assertEqual((self.root / "berth.log").read_text().splitlines(),
                         [json.dumps(["board", "--reservation", "r1", "--json"])])
        lines = (self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIsNotNone(datetime.fromisoformat(lines[0].split()[0]).tzinfo)
        self.assertIn("phase=34h reservation_id=r1 run_id=c1 mapping_session=" + source, lines[0])
        posts = (self.root / "posts.log").read_text().splitlines()
        self.assertEqual([cast(list[str], json.loads(post)) for post in posts],
                         [[str(Path(phase_reservation.__file__).with_name("board.sh")), "post", str(self.session),
                           "director", "status", lines[0]]])
        before = (self.directory / phase_reservation.STATE_FILE).read_bytes()
        self.assertEqual(self.repair().returncode, 0)
        self.assertEqual((self.directory / phase_reservation.STATE_FILE).read_bytes(), before)
        self.assertEqual((self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines(), lines)
        self.assertEqual((self.root / "posts.log").read_text().splitlines(), posts)

    def test_a_checkpoint_released_active_record_can_claim_a_new_reservation(self) -> None:
        head = phase_reservation.commit_id(self.repo, "HEAD")
        self.environment["REPAIR_CLAIM_HEAD"] = head
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(head + "\n")
        _ = (self.directory / phase_reservation.BASELINE_STATUS_FILE).write_text("?? existing.txt\n")
        _ = (self.directory / phase_reservation.FILES_FILE).write_text("changed.txt\n")
        for status in ("released_after_checkpoint", "outstanding"):
            for mapping, post_failure in (({}, False), ({DIRECTOR_SESSION + ".phase-34h": "r1"}, False), ({}, True)):
                with self.subTest(status=status, mapping=mapping, post_failure=post_failure):
                    for path in (self.directory / phase_reservation.STATE_FILE,
                                 self.directory / phase_reservation.REPAIRS_FILE,
                                 self.root / "posts.log", self.root / "berth.log"):
                        path.unlink(missing_ok=True)
                    _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
                    self.assertTrue(phase_reservation.record_active(
                        self.directory, phase_reservation.Acquisition("r1", "c1", head)))
                    self.map_sessions(mapping)
                    self.board({"r1": status})
                    kept = {name: (self.directory / name).read_bytes() for name in (
                        phase_reservation.BOARD_RESULT_FILE, phase_reservation.BASELINE_FILE,
                        phase_reservation.BASELINE_STATUS_FILE, phase_reservation.FILES_FILE)}
                    if post_failure:
                        original = (self.directory / phase_reservation.STATE_FILE).read_bytes()
                        self.environment["REPAIR_POST_FAIL"] = "1"
                        try:
                            failed = self.repair()
                        finally:
                            del self.environment["REPAIR_POST_FAIL"]
                        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                        self.assertEqual((self.directory / phase_reservation.STATE_FILE).read_bytes(), original)
                        self.assertEqual(failed.stdout, "")
                        self.assertEqual(len(failed.stderr.splitlines()), 1)
                        self.assertIn("board post failed", failed.stderr)
                        self.assertIn("record unchanged", failed.stderr)
                        self.assertEqual(len((self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines()), 1)
                        retried = self.repair()
                        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
                        self.assertEqual(self.state(), {"kind": "enrolled_awaiting_first_touch", "phase": "34h"})
                        self.assertEqual(shlex.split(retried.stdout.splitlines()[-1]), [
                            "python3", str(Path(phase_reservation.__file__).resolve()), "claim", "--session-dir",
                            str(self.session), "--phase", "34h", "--repo", str(self.repo)])
                        retry_lines = (self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines()
                        self.assertEqual(len(retry_lines), 2)
                        for line in retry_lines:
                            self.assertIn("reservation_id=r1", line)
                            self.assertIn("board_status=" + status, line)
                        retry_posts = (self.root / "posts.log").read_text().splitlines()
                        self.assertEqual([cast(list[str], json.loads(post)) for post in retry_posts], [[
                            str(Path(phase_reservation.__file__).with_name("board.sh")), "post", str(self.session),
                            "director", "status", retry_lines[-1]]])
                        self.assertEqual({name: (self.directory / name).read_bytes() for name in kept}, kept)
                        continue
                    result = self.repair()
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self.state(), {"kind": "enrolled_awaiting_first_touch", "phase": "34h"})
                    self.assertEqual({name: (self.directory / name).read_bytes() for name in kept}, kept)
                    self.assertFalse((self.directory / phase_reservation.RELEASED_FILE).exists())
                    command = shlex.split(result.stdout.splitlines()[-1])
                    self.assertEqual(command, ["python3", str(Path(phase_reservation.__file__).resolve()), "claim",
                                               "--session-dir", str(self.session), "--phase", "34h",
                                               "--repo", str(self.repo)])
                    lines = (self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines()
                    self.assertEqual(len(lines), 1)
                    self.assertIsNotNone(datetime.fromisoformat(lines[0].split()[0]).tzinfo)
                    self.assertIn("phase=34h", lines[0])
                    self.assertIn("reservation_id=r1", lines[0])
                    self.assertIn("board_status=" + status, lines[0])
                    posts = (self.root / "posts.log").read_text().splitlines()
                    self.assertEqual([cast(list[str], json.loads(post)) for post in posts],
                                     [[str(Path(phase_reservation.__file__).with_name("board.sh")),
                                       "post", str(self.session), "director", "status", lines[0]]])
                    claim = self.run_verb("claim")
                    self.assertEqual(claim.returncode, 0, claim.stdout + claim.stderr)
                    self.assertEqual(self.state(), {"kind": "active", "active_phase_reservation": {
                        "reservation_id": "r2", "coordination_run_id": "c2", "phase": "34h",
                        "phase_start_head": head}})
                    calls = [cast(list[str], json.loads(line))
                             for line in (self.root / "berth.log").read_text().splitlines()]
                    self.assertEqual([call for call in calls if call[0] == "check"],
                                     [["check", "changed.txt", "--json"]])
                    self.assertEqual({name: (self.directory / name).read_bytes() for name in kept}, kept)
                    self.assertEqual((self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines(), lines)
                    self.assertEqual((self.root / "posts.log").read_text().splitlines(), posts)

    def test_an_active_record_without_checkpoint_release_proof_keeps_its_files(self) -> None:
        for case in ("release_marker", "unreadable_board", "released", "unknown", "finished_phase", "unreadable_mapping"):
            with self.subTest(case=case):
                self.recorder_phases("34h")
                self.map_sessions({})
                _ = (self.directory / phase_reservation.STATE_FILE).write_text(json.dumps(ACTIVE, indent=2) + "\n")
                _ = (self.directory / phase_reservation.BOARD_RESULT_FILE).write_text("board_ready\n")
                marker = self.directory / phase_reservation.RELEASED_FILE
                marker.unlink(missing_ok=True)
                self.board({"r1": "released_after_checkpoint"})
                if case == "release_marker":
                    _ = marker.write_text("b" * 40 + "\n")
                elif case == "unreadable_board":
                    _ = (self.root / "board.json").write_text("not JSON")
                elif case == "finished_phase":
                    self.recorder_phases()
                elif case == "unreadable_mapping":
                    self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r2"})
                    self.board({"r1": "released_after_checkpoint", "r2": ""})
                else:
                    self.board({"r1": case})
                before = self.record_bytes()
                result = self.repair()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.record_bytes(), before)
                self.assertNotIn(" enroll ", result.stderr)
                self.assertNotIn(" claim ", result.stderr)
                self.assertFalse((self.root / "posts.log").exists())

    def test_a_released_mapping_prints_reopen_commands_without_writing(self) -> None:
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        self.board({"r1": "released"})
        self.assert_reopen_refusal(self.repair())

    def test_an_existing_live_active_record_is_preserved_byte_for_byte(self) -> None:
        path = self.directory / phase_reservation.STATE_FILE
        original = json.dumps(ACTIVE, indent=2) + "\n"
        _ = path.write_text(original)
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "another"})
        result = self.repair()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("r1", result.stdout)
        self.assertEqual(path.read_text(), original)
        self.assertFalse((self.directory / phase_reservation.REPAIRS_FILE).exists())
        self.assertFalse((self.root / "posts.log").exists())

    def test_bare_director_mapping_is_accepted_only_without_another_open_phase(self) -> None:
        self.map_sessions({DIRECTOR_SESSION: "r1"})
        sibling = phase_reservation.phase_directory(self.session, "35")
        sibling.mkdir()
        _ = phase_reservation.enroll(sibling, "35", "board_ready")
        self.recorder_phases("34h", "35")
        self.assert_reopen_refusal(self.repair())
        _ = phase_reservation.clear(sibling)
        self.recorder_phases("34h")
        self.assertEqual(self.repair().returncode, 0)
        self.assertEqual(self.state(), ACTIVE)
        self.assertIn("mapping_session=" + DIRECTOR_SESSION,
                      (self.directory / phase_reservation.REPAIRS_FILE).read_text())

    def test_bare_director_mapping_does_not_skip_a_siblings_lost_record(self) -> None:
        self.map_sessions({DIRECTOR_SESSION: "r1"})
        self.recorder_phases("34h", "35")
        phase_reservation.phase_directory(self.session, "35").mkdir()
        self.assert_reopen_refusal(self.repair())

    def test_a_phase_mapping_is_accepted_with_a_sibling_open(self) -> None:
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        sibling = phase_reservation.phase_directory(self.session, "35")
        _ = phase_reservation.enroll(sibling, "35", "board_ready")
        self.recorder_phases("34h", "35")
        self.assertEqual(self.repair().returncode, 0)
        self.assertEqual(self.state(), ACTIVE)
        self.assertEqual(phase_reservation.read_state(sibling),
                         {"kind": "enrolled_awaiting_first_touch", "phase": "35"})

    def test_a_missing_baseline_or_unreadable_board_never_creates_an_active_record(self) -> None:
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        (self.directory / phase_reservation.BASELINE_FILE).unlink()
        self.assertEqual(self.repair().returncode, 2)
        self.assertEqual(self.record_files(), [])
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text("a" * 40)
        _ = (self.root / "board.json").write_text("not JSON")
        self.assert_reopen_refusal(self.repair())

    def test_a_released_phase_mapping_does_not_adopt_the_directors_different_reservation(self) -> None:
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "released-phase", DIRECTOR_SESSION: "r1"})
        self.assert_reopen_refusal(self.repair())

    def test_pending_checkpoint_release_proof_is_not_overwritten_by_repair(self) -> None:
        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        self.assertTrue(phase_reservation.record_active(self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40)))
        phase_reservation.committed(self.directory, "b" * 40)
        original = (self.directory / phase_reservation.STATE_FILE).read_bytes()
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r1"})
        for status in ("active", "outstanding", "released_after_checkpoint"):
            with self.subTest(status=status):
                self.board({"r1": status})
                self.assertEqual(self.repair().returncode, 2)
                self.assertEqual((self.directory / phase_reservation.STATE_FILE).read_bytes(), original)
                self.assertFalse((self.directory / phase_reservation.REPAIRS_FILE).exists())
                self.assertFalse((self.root / "posts.log").exists())

    def test_a_checkpoint_during_a_repair_keeps_its_pending_release_record(self) -> None:
        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        self.assertTrue(phase_reservation.record_active(self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40)))
        self.map_sessions({DIRECTOR_SESSION + ".phase-34h": "r2"})
        repair_thread = current_thread()
        checkpoint_waits = Event()
        guard = LauncherHangGuard("checkpoint during repair")
        acquire = worker_lifecycle.acquire_flock
        statuses = {"r1": "released_after_checkpoint", "r2": "active"}
        checkpoints: list[Future[None]] = []

        def contend(handle: int | worker_lifecycle.LockFileDescriptor, *, mode: int = fcntl.LOCK_EX,
                    deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
            if current_thread() is not repair_thread:
                try:
                    acquire(handle, mode=mode | fcntl.LOCK_NB, deadline=deadline)
                    checkpoint_waits.set()
                    return
                except BlockingIOError:
                    checkpoint_waits.set()
            acquire(handle, mode=mode, deadline=deadline)

        with ThreadPoolExecutor(max_workers=1) as worker:
            def board_status(_root: Path, reservation: str) -> str:
                if reservation == "r1" and not checkpoints:
                    # The checkpoint starts after the repair has read the record and before it writes.
                    checkpoints.append(worker.submit(phase_reservation.committed, self.directory, "b" * 40))
                    # Without the phase lock the checkpoint finishes here, and the repair then overwrites it.
                    checkpoints[0].add_done_callback(lambda _: checkpoint_waits.set())
                    guard.event(checkpoint_waits)
                return statuses[reservation]

            with guard.protect(), mock.patch.dict(os.environ, self.environment), \
                    mock.patch.object(phase_reservation, "lifecycle", board_status), \
                    mock.patch.object(worker_lifecycle, "acquire_flock", contend), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(phase_reservation.main(["repair", "--session-dir", str(self.session),
                                                         "--phase", "34h", "--repo", str(self.repo)]), 0)
                guard.result(checkpoints[0])
        state = self.state()
        self.assertEqual(state["kind"], phase_reservation.PENDING)
        self.assertEqual(cast(dict[str, object], state[phase_reservation.PENDING_FIELD])["checkpoint_commit"], "b" * 40)
        self.assertEqual(cast(dict[str, object], state[phase_reservation.PENDING_FIELD])["reservation_id"], "r2")


HELD_BERTH = r'''#!__PYTHON__
import json, os, subprocess, sys
with open(os.environ["HELD_BERTH_LOG"], "a") as log:
    log.write(json.dumps([os.getcwd(), *sys.argv[1:]]) + "\n")
board = json.load(open(os.environ["HELD_BOARD"]))
if sys.argv[1] == "release":
    if board.get("refuse"):
        print(json.dumps({"message": "ledger busy"}))
        sys.exit(6)
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    board[sys.argv[2]] = {"status": "outstanding", "protected_tip": head}
    json.dump(board, open(os.environ["HELD_BOARD"], "w"))
    print(json.dumps({"payload": {"data": {"status": "checkpointed"}}}))
else:
    print(json.dumps({"payload": {"data": {"lifecycle": board.get(sys.argv[3], {"status": "active"})}}}))
'''


@final
class HeldForTicketTests(unittest.TestCase):
    """A style ticket's checkpoint keeps its reservation, and `release-held` releases it at the ticket's merge."""

    root: Path = Path()
    repo: Path = Path()
    session: Path = Path()
    checkpoint: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, self.root)
        self.repo = self.root / "unit worktree"
        self.repo.mkdir()
        _ = subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True, capture_output=True)
        self.checkpoint = self.commit("checkpoint")
        self.session = self.root / "unit session"
        phase_reservation._write_state(phase_reservation.phase_directory(self.session, "34h"), ACTIVE)  # pyright: ignore[reportPrivateUsage]
        binary = self.root / "bin"
        binary.mkdir()
        berth = binary / "cargo-berth"
        _ = berth.write_text(HELD_BERTH.replace("__PYTHON__", sys.executable))
        berth.chmod(0o755)
        self.board({})
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
            "HELD_BERTH_LOG": str(self.root / "berth.log"), "HELD_BOARD": str(self.root / "board.json")})))

    def commit(self, message: str) -> str:
        _ = subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "commit", "-q", "--allow-empty", "-m", message], check=True, capture_output=True)
        return subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True).stdout.strip()

    def board(self, lifecycles: dict[str, object]) -> None:
        _ = (self.root / "board.json").write_text(json.dumps(lifecycles))

    def berth_calls(self) -> list[list[str]]:
        log = self.root / "berth.log"
        return [cast(list[str], json.loads(line)) for line in log.read_text().splitlines()] if log.exists() else []

    def run_verb(self, *arguments: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = phase_reservation.main([*arguments, "--session-dir", str(self.session), "--phase", "34h"])
        return code, output.getvalue(), errors.getvalue()

    def release(self, ticket: str = "names-1", merged: str = "HEAD") -> tuple[int, str, str]:
        """`release-held` for the ticket's merge of `merged`, the worktree's HEAD unless named."""
        return self.run_verb("release-held", "--ticket", ticket, "--merged", merged)

    def state(self) -> dict[str, object]:
        return phase_reservation.read_state(phase_reservation.phase_directory(self.session, "34h"))

    def hold(self) -> None:
        self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint, "--ticket", "names-1", "--repo",
                                       str(self.repo))[0], 0)

    def test_a_style_checkpoint_keeps_the_reservation_until_its_ticket_merge_releases_it(self) -> None:
        self.hold()
        self.assertEqual(self.state(), {"kind": phase_reservation.PENDING, phase_reservation.PENDING_FIELD: {
            **cast(dict[str, object], ACTIVE["active_phase_reservation"]), "checkpoint_commit": self.checkpoint,
            "held_for_ticket": "names-1", "worktree": str(self.repo)}})
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.release(), (0, "phase 34h: released reservation r1\n", ""))
        self.assertIn([str(self.repo), "release", "r1", "--json"], self.berth_calls())
        self.assertEqual(self.state(), {})
        phase_dir = phase_reservation.phase_directory(self.session, "34h")
        self.assertEqual((phase_dir / phase_reservation.RELEASED_FILE).read_text(), self.checkpoint + "\n")
        calls = self.berth_calls()
        # A repeated merge finds no held reservation and calls berth no more.
        self.assertEqual(self.release(),
                         (0, "phase 34h: no reservation held for ticket names-1\n", ""))
        self.assertEqual(self.berth_calls(), calls)

    def test_another_tickets_merge_and_a_plain_checkpoint_release_nothing(self) -> None:
        self.hold()
        self.assertEqual(self.release("names-2")[:2],
                         (0, "phase 34h: no reservation held for ticket names-2\n"))
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)
        phase_reservation._write_state(phase_reservation.phase_directory(self.session, "34h"), ACTIVE)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint, "--repo", str(self.repo)),
                         (0, f"phase 34h: {phase_reservation.PENDING}\n", ""))
        # Every other unit's checkpoint writes the pending state as before, and ticket merge never releases it.
        self.assertEqual(self.state(), {"kind": phase_reservation.PENDING, phase_reservation.PENDING_FIELD: {
            **cast(dict[str, object], ACTIVE["active_phase_reservation"]), "checkpoint_commit": self.checkpoint}})
        self.assertEqual(self.release()[0], 0)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)
        self.assertEqual(self.berth_calls(), [])

    def test_a_worktree_off_its_checkpoint_keeps_the_reservation_held(self) -> None:
        self.hold()
        moved = self.commit("later")
        code, _, errors = self.release()
        self.assertEqual(code, 2)
        self.assertIn(f"is at {moved[:7]}, not checkpoint {self.checkpoint[:7]}; reservation r1 stays held", errors)
        self.assertNotIn("release", [call[1] for call in self.berth_calls()])
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)

    def test_a_release_berth_does_not_confirm_keeps_the_reservation_held(self) -> None:
        self.hold()
        self.board({"refuse": True})
        code, _, errors = self.release()
        self.assertEqual(code, 2)
        self.assertIn(f"berth did not release reservation r1 at checkpoint {self.checkpoint[:7]}: ledger busy", errors)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)
        # A checkpoint berth holds at another tip is another release: this one is not made.
        self.board({"r1": {"status": "outstanding", "protected_tip": "c" * 40}})
        code, _, errors = self.release()
        self.assertEqual(code, 2)
        self.assertIn(f"berth shows reservation r1 outstanding, not active or released at checkpoint {self.checkpoint[:7]}", errors)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)
        self.assertEqual([call[1] for call in self.berth_calls()].count("release"), 1)

    def test_a_release_an_earlier_merge_made_is_confirmed_without_another(self) -> None:
        for status in ("outstanding", "released_after_checkpoint"):
            with self.subTest(status=status):
                phase_reservation._write_state(phase_reservation.phase_directory(self.session, "34h"), ACTIVE)  # pyright: ignore[reportPrivateUsage]
                self.hold()
                self.board({"r1": {"status": status, "protected_tip": self.checkpoint}})
                self.assertEqual(self.release()[0], 0)
                self.assertEqual(self.state(), {})
        self.assertEqual({call[1] for call in self.berth_calls()}, {"board"})

    def commit_tree(self, message: str, *parents: str) -> str:
        """A commit off the worktree's branch on these parents; with none it shares no history with the checkpoint."""
        tree = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD^{tree}"], check=True, capture_output=True,
                              text=True).stdout.strip()
        options = [option for parent in parents for option in ("-p", parent)]
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "commit-tree", tree, *options, "-m", message], check=True, capture_output=True,
                              text=True).stdout.strip()

    def assert_held_at(self, tip: str, merged: str) -> None:
        """berth's release at `tip` does not count for the merge of `merged`: the reservation stays held."""
        self.board({"r1": {"status": "released_after_checkpoint", "protected_tip": tip}})
        code, _, errors = self.release(merged=merged)
        self.assertEqual(code, 2)
        self.assertIn(f"berth shows reservation r1 released_after_checkpoint, not active or released at checkpoint "
                      + f"{self.checkpoint[:7]} or at a later commit that {merged[:7]} contains; it stays held", errors)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)
        self.assertEqual({call[1] for call in self.berth_calls()}, {"board"})

    def test_a_release_at_a_later_merge_the_merged_commit_contains_is_confirmed(self) -> None:
        self.hold()
        # The unit merges style/main after its checkpoint and berth releases there (cargo-liner ticket 90).
        later = self.commit("merge style/main")
        merged = self.commit_tree("showrunner merge", later)
        self.board({"r1": {"status": "released_after_checkpoint", "protected_tip": later}})
        self.assertEqual(self.release(merged=merged[:8]), (0, "phase 34h: released reservation r1\n", ""))
        self.assertEqual(self.state(), {})
        self.assertEqual({call[1] for call in self.berth_calls()}, {"board"})

    def test_a_release_at_a_tip_after_no_checkpoint_keeps_the_reservation_held(self) -> None:
        self.hold()
        unrelated = self.commit_tree("another branch")
        self.assert_held_at(unrelated, self.commit_tree("showrunner merge", self.checkpoint, unrelated))

    def test_a_release_at_a_later_tip_the_merged_commit_lacks_keeps_the_reservation_held(self) -> None:
        self.hold()
        later = self.commit("merge style/main")
        self.assert_held_at(later, self.commit_tree("showrunner merge", self.checkpoint))

    def test_a_release_at_the_checkpoint_counts_whatever_the_merged_commit(self) -> None:
        self.hold()
        self.board({"r1": {"status": "released_after_checkpoint", "protected_tip": self.checkpoint}})
        self.assertEqual(self.release(merged=self.commit_tree("another branch"))[0], 0)
        self.assertEqual(self.state(), {})

    def test_a_merged_name_that_is_no_commit_keeps_the_reservation_held(self) -> None:
        self.hold()
        code, _, errors = self.release(merged="no-such-commit")
        self.assertEqual(code, 2)
        self.assertIn(f"merged commit 'no-such-commit' names no single commit in {self.repo}; reservation r1 stays held", errors)
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)

    def record_checkpoint(self, commit: str) -> None:
        """Rewrite the pending record's checkpoint, as cargo-liner ticket 59's record held it in short form."""
        phase_dir = phase_reservation.phase_directory(self.session, "34h")
        state = phase_reservation.read_state(phase_dir)
        pending = cast(dict[str, object], state[phase_reservation.PENDING_FIELD])
        phase_reservation._write_state(phase_dir, {**state, phase_reservation.PENDING_FIELD: {  # pyright: ignore[reportPrivateUsage]
            **pending, "checkpoint_commit": commit}})

    def test_committed_records_the_full_id_of_any_commit_name(self) -> None:
        for ticket in ("names-1", ""):
            with self.subTest(ticket=ticket):
                phase_reservation._write_state(phase_reservation.phase_directory(self.session, "34h"), ACTIVE)  # pyright: ignore[reportPrivateUsage]
                held = ("--ticket", ticket) if ticket else ()
                self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint[:7], *held, "--repo", str(self.repo))[0], 0)
                pending = cast(dict[str, object], self.state()[phase_reservation.PENDING_FIELD])
                self.assertEqual(pending["checkpoint_commit"], self.checkpoint)

    def test_committed_refuses_a_name_that_is_no_commit(self) -> None:
        tree = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD^{tree}"], check=True, capture_output=True,
                              text=True).stdout.strip()
        for name in ("no-such-commit", tree):
            with self.subTest(name=name):
                code, _, errors = self.run_verb("committed", "--commit", name, "--ticket", "names-1", "--repo", str(self.repo))
                self.assertEqual(code, 2)
                self.assertIn(f"{name!r} names no single commit in {self.repo}", errors)
                self.assertEqual(self.state(), ACTIVE)

    def test_clear_resolves_the_released_name_in_its_repo(self) -> None:
        self.hold()
        other = self.root / "other repo"
        other.mkdir()
        _ = subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, capture_output=True)
        # A prefix of the checkpoint that the named repo does not resolve, as an ambiguous one, is refused.
        code, _, errors = self.run_verb("clear", "--released", self.checkpoint[:7], "--repo", str(other))
        self.assertEqual(code, 2)
        self.assertIn(f"{self.checkpoint[:7]!r} names no single commit in {other}", errors)
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)
        # A name that is no prefix of the checkpoint, and resolves to it, is taken; the marker keeps the full id.
        self.assertEqual(self.run_verb("clear", "--released", "HEAD", "--repo", str(self.repo)), (0, "phase 34h: cleared\n", ""))
        self.assertEqual(self.state(), {})
        phase_dir = phase_reservation.phase_directory(self.session, "34h")
        self.assertEqual((phase_dir / phase_reservation.RELEASED_FILE).read_text(), self.checkpoint + "\n")

    def test_a_record_stored_short_clears_with_that_string_alone(self) -> None:
        self.hold()
        self.record_checkpoint(self.checkpoint[:8])
        self.assertEqual(self.run_verb("clear", "--released", self.checkpoint[:8], "--repo", str(self.root / "no repo"))[0], 0)
        self.assertEqual(self.state(), {})

    def test_a_short_record_released_by_berth_at_its_checkpoint_clears(self) -> None:
        self.hold()
        self.record_checkpoint(self.checkpoint[:8])
        self.board({"r1": {"status": "released_after_checkpoint", "protected_tip": self.checkpoint,
                           "disposition": "integrated"}})
        self.assertEqual(phase_reservation.release_held(phase_reservation.phase_directory(self.session, "34h"), "names-1", "HEAD"), "r1")
        self.assertEqual(self.state(), {})
        self.assertEqual({call[1] for call in self.berth_calls()}, {"board"})

    def test_a_short_record_with_an_active_reservation_releases_at_its_checkpoint(self) -> None:
        self.hold()
        self.record_checkpoint(self.checkpoint[:8])
        self.assertEqual(self.release(), (0, "phase 34h: released reservation r1\n", ""))
        self.assertIn([str(self.repo), "release", "r1", "--json"], self.berth_calls())
        self.assertEqual(self.state(), {})

    def test_a_recorded_checkpoint_that_names_no_commit_keeps_the_reservation_held(self) -> None:
        self.hold()
        self.record_checkpoint("c" * 40)
        code, _, errors = self.release()
        self.assertEqual(code, 2)
        self.assertIn(f"checkpoint {'c' * 40!r} names no single commit in {self.repo}; reservation r1 stays held", errors)
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state()["kind"], phase_reservation.PENDING)


if __name__ == "__main__":
    _ = unittest.main()

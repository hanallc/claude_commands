#!/usr/bin/env python3
"""Tests for the phase reservation state verbs: enroll, committed, clear, and restore on reopen."""
from __future__ import annotations

import contextlib
import fcntl
import functools
import io
import json
import os
import pwd
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import traceback
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread, current_thread
from types import CodeType, ModuleType
from typing import cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo


from scripts.direct import phase_reservation, plan_history, recorder_state, work_record  # noqa: E402
from scripts.agents import remote, worker_lifecycle
from scripts.berth import work_name
from scripts.copies.copies_test_support import copy_fixture_snapshot
from scripts.lib import atomic_file, berth_bound, build_folders, conf, conf_fixture, git_files, session_folder
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.python_startup.message_guard_test_support import private_report
from scripts.production import staff
from scripts.production.cli_fixture import invoke_cli, process_boundary, process_boundary_for_case
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, fixture_unit_location, isolated_staff_file
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.worktree import worktree_records, worktrees

ACTIVE: dict[str, object] = {"kind": "active", "active_phase_reservation": {
    "reservation_id": "r1", "coordination_run_id": "c1", "phase": "34h", "phase_start_head": "a" * 40}}


def checkout_board(checkout: Path) -> dict[str, object]:
    (git_files.at(checkout).common_dir / phase_reservation.LEDGER_DIRECTORY).mkdir(exist_ok=True)
    entry = {"reservation_id": "fixture-claim", "target": "refs/heads/main",
             "holder": {"worktree_root": str(checkout), "branch": "topic"},
             "source": {"kind": "explicit"}, "scopes": [{"kind": "file", "path": "code.txt"}],
             "merge_extent": {"status": "not_derived", "protection": [{"kind": "file", "path": "code.txt"}]},
             "lifecycle": "active", "edit_blocking_status": "blocking"}
    empty: dict[str, object] = {"journal_position": {}, "entries": []}
    data = {"targets": [{"reservations": [entry]}], "ready_now": empty, "waiting": empty,
            "unresolved_overlaps": empty, "unconstrained_reservations": empty, "resolved": empty}
    return {"output_contract_version": 6, "verb": "board", "status": "board_ready",
             "payload": {"kind": "board", "data": data}}


def busy_checkout_ledger(root: Path, checkout: Path, environment: dict[str, str]) -> str:
    """Give a fixture a readable board and a busy ledger at release time."""
    folder = root / "berth-bin"
    folder.mkdir()
    board = checkout_board(checkout)
    command = folder / "cargo-berth"
    _ = command.write_text(f"""#!/bin/sh
if [ "$1" = board ]; then
    echo {shlex.quote(json.dumps(board))}
    exit 0
fi
echo '{{"verb":"release","status":"ledger_busy","message":"fixture ledger busy"}}'
exit 1
""")
    command.chmod(0o755)
    return str(folder) + os.pathsep + environment["PATH"]


def record_unit(test: unittest.TestCase, run: Path, home: Path, phase: str, *,
                configuration: Path, name: str = "reservation") -> None:
    """Record a private unit and its durable run owner."""
    _ = test.enterContext(isolated_staff_file(
        run / "staff.json", {"CONF_DIR": str(configuration)}, message_root=configuration.parent))
    _ = (run / "staff.json").write_text(json.dumps({"schema": 2, "rows": []}))
    owner = fixture_member("showrunner", name="reservation")
    row = fixture_unit_location(owner, name, home)
    _ = (run / plan_history.STATE_FILENAME).write_text(json.dumps({
        "owner_staff_id": row.id, "open_phases": [{"id": phase, "status": "active"}]}))


def fixture_git_patch(root: Path) -> contextlib.AbstractContextManager[object]:
    """Patch in the fixture Git environment for direct commands and their children."""
    # Stop repository discovery at the fixture root, even when TMPDIR sits inside a checkout.
    environment = {**fixture_git_environment(root), "GIT_CEILING_DIRECTORIES": str(root.resolve().parent)}
    return cast(contextlib.AbstractContextManager[object], mock.patch.dict(os.environ, environment, clear=True))


def isolate_fixture_git(test: unittest.TestCase, root: Path) -> None:
    """Use the fixture Git environment for direct commands and their children."""
    _ = test.enterContext(fixture_git_patch(root))


def model_worktree_environment(root: Path, configuration: Path) -> dict[str, str]:
    """Give worktree creation private roots and records."""
    configuration.mkdir(parents=True, exist_ok=True)
    fields = ("system", "temporary", "build", "build.natedev", "gate", "gate.mac-linux", "scratch",
              "copies", "workspace", "session", "session.natedev")
    roots = "".join(f"roots.{key}={root / ('worktrees' if key == 'workspace' else key.split('.')[0])}\n"
                    for key in fields)
    limits = """\
# whole: 1..
names.suffix_length=8
# whole: 1..64
names.repository_key_length=8
# range: 0..
locks.probe_wait_seconds=1
# range: 0.001..
locks.probe_retry_seconds=0.01
"""
    build = conf_fixture.config_lines("build_folders.conf", "", overrides=roots + limits, settings=conf.settings,
                                      decimal=conf.decimal)
    _ = (configuration / "build_folders.conf").write_text("\n".join(build) + "\n")
    staff_settings = configuration / "staff.conf"
    if not staff_settings.exists():
        _ = staff_settings.write_text(conf_fixture.TEST_CONFIG_DEFAULTS["staff.conf"] + """\
# range: 0.001..
operation_lock_seconds=30
# range: 0.001..
remote_seconds=20
# range: 1..
delivery_receipt_days=7
""")
    copies = configuration / "copies.conf"
    _ = copies.write_text("# range: 0.001..\ngit_timeout_seconds=30\n")
    (root / "git-templates").mkdir()
    return model_worktree_variables(root, configuration)


def model_worktree_variables(root: Path, configuration: Path) -> dict[str, str]:
    """Name the private roots and records that model_worktree_environment wrote."""
    return {"HOME": str(root), "TMPDIR": str(root), "CONF_DIR": str(configuration),
            "WORKTREES_STATE_DIR": str(root / "worktree-records"), "GIT_TEMPLATE_DIR": str(root / "git-templates")}


def make_fixture_worktree(source: Path, unit: str, short_name: str) -> Path:
    """Create a linked checkout and save its record through the model."""
    main = worktree_records.main_checkout(source)
    _ = subprocess.run(["git", "-C", str(main), "config", "remote.origin.url", str(main.with_suffix(".git"))],
                       check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
    config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
    with config.open("a") as settings:
        _ = settings.write(conf_fixture.main_checkout_setting(main.name, main))
    return worktrees.make(main.name, unit, short_name,
                          worktrees.FrozenWorktreeSource(source, phase_reservation.commit_id(source, "HEAD")))


RETIRED_ORPHAN: dict[str, object] = {"reservation_id": "r2", "lifecycle": {
    "status": "released_without_checkpoint", "disposition": {"kind": "retired_orphan"}}}
UNKNOWN_RESERVATION: dict[str, object] = {"reservation_id": "r2", "status": "unknown_reservation"}


@final
class WorktreeAttributionTests(unittest.TestCase):
    session: Path = Path()
    main: Path = Path()
    first: Path = Path()
    second: Path = Path()
    case: Path = Path()
    template: Path = Path()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        """Make the repository and its two model worktrees once; each test gets a copy at the same path."""
        folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.case = folder / "case"
        cls.template = folder / "template"
        cls.case.mkdir()
        main = cls.case / "rust" / "fixture"
        with build_folders.independent_publications(), fixture_git_patch(cls.case), mock.patch.dict(
                os.environ, model_worktree_environment(cls.case, cls.case / "config")):
            main.mkdir(parents=True)
            for command in (
                ["init", "-q", "-b", "main"],
                ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "base"],
            ):
                _ = subprocess.run(["git", "-C", str(main), *command], check=True, capture_output=True,
                                   timeout=TEST_HANG_GUARD_SECS)
            cls.first = make_fixture_worktree(main, "reservation", "home")
            cls.second = make_fixture_worktree(main, "reservation", "p2")
        (cls.case / "run").mkdir()
        _ = cls.case.rename(cls.template)

    @override
    def setUp(self) -> None:
        root = self.case
        # Git records absolute paths, so the copy goes back to the path where the template was made.
        copy_fixture_snapshot(self.template, root)
        self.addCleanup(shutil.rmtree, root)
        _ = self.enterContext(build_folders.independent_publications())
        isolate_fixture_git(self, root)
        self.session = root / "run"
        self.main = root / "rust" / "fixture"
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, model_worktree_variables(root, root / "config"))))
        record_unit(self, self.session, self.first, "1", configuration=root / "config")

    def phases(self, worktrees: dict[str, Path]) -> list[phase_reservation.OpenPhase]:
        records = [{"id": name, "instance_id": name, "status": "active"} for name in ("1", "2")]
        state = cast(dict[str, object], json.loads((self.session / plan_history.STATE_FILENAME).read_text()))
        state["open_phases"] = records
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps(state))
        for name in ("1", "2"):
            directory = phase_reservation.phase_directory(self.session, name)
            directory.mkdir(parents=True)
            _ = (directory / phase_reservation.FILES_FILE).write_text("scripts/direct/verify.sh\n")
            _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name("director", name))
        for name, worktree in worktrees.items():
            code, errors = self.claim(name, worktree)
            self.assertEqual(code, 0, errors)
        return phase_reservation.open_phases(self.session)

    def claim(self, phase: str, root: Path | None = None, *order: str) -> tuple[int, str]:
        output, errors = io.StringIO(), io.StringIO()
        args = ["claim", "--session-dir", str(self.session), "--phase", phase, *order]
        if root is not None:
            args.extend(["--repo", str(root)])
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = phase_reservation.main(args)
        return code, errors.getvalue()

    def worktree_with_a_mapped_name(self) -> tuple[phase_reservation.OpenPhase, str]:
        """Phase 2 has its own worktree and no work name. Berth maps an earlier name to reservation r1."""
        phase = next(each for each in self.phases({"2": self.second}) if each.phase == "2")
        first = "reservation.2026-12-14.21:40:49"
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir(exist_ok=True)
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            "fixture-session": {"reservation_id": "r1", "coordination_run_id": "c1"},
            first: {"reservation_id": "r1", "coordination_run_id": "c1"}}}))
        (phase.directory / work_name.WORK_NAME_FILE).unlink(missing_ok=True)
        shutil.rmtree(phase.directory / phase_reservation.INSTANCE_NAMES_DIR, ignore_errors=True)
        return phase, first

    def test_a_worktree_gets_no_second_work_name_while_the_board_is_unavailable(self) -> None:
        # List 6219: the old code read an unavailable board as no reservation, and saved a new name.
        from scripts.lib import berth_board

        phase, _ = self.worktree_with_a_mapped_name()
        with (mock.patch.object(berth_board, "read_board", return_value=berth_board.BoardUnavailable("timed out")),
              self.assertRaisesRegex(phase_reservation.StateRefused, r"board unavailable \(timed out\)")):
            _ = phase_reservation._start_work_name(phase, session_id="fixture-session")  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(work_name.read_work_name(phase.directory), "")

    def test_a_phase_worktree_keeps_the_work_name_of_its_first_reservation(self) -> None:
        # List 3085: a second name for the same worktree made a second reservation, and berth refused the release.
        from scripts.lib import berth_board

        phase, first = self.worktree_with_a_mapped_name()
        directory = phase.directory
        for holder, kept in ((self.second, True), (self.first, False)):
            with self.subTest(holder=holder.name):
                (directory / work_name.WORK_NAME_FILE).unlink(missing_ok=True)
                shutil.rmtree(directory / phase_reservation.INSTANCE_NAMES_DIR, ignore_errors=True)
                board = berth_board.Board((berth_board.Reservation("r1", "refs/heads/main", holder, "fixture", (),
                                                                 "active", "blocking"),))
                with mock.patch.object(berth_board, "read_board", return_value=board):
                    name = phase_reservation._start_work_name(phase, session_id="fixture-session")  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(name == first, kept, name)
                self.assertEqual(work_name.read_work_name(directory), name)

    @staticmethod
    def git(root: Path, *command: str) -> str:
        return subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               *command], check=True, capture_output=True, text=True,
                              timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def test_changed_paths_leave_out_what_the_target_already_has(self) -> None:
        # List 3085: a baseline kept from an earlier checkout names the target's own history.
        baseline = self.git(self.second, "rev-parse", "HEAD")
        _ = (self.main / "target.txt").write_text("target\n")
        _ = self.git(self.main, "add", "target.txt")
        _ = self.git(self.main, "commit", "-q", "-m", "target work")
        _ = self.git(self.second, "merge", "-q", "--ff-only", "main")
        _ = (self.second / "phase.txt").write_text("phase\n")
        _ = self.git(self.second, "add", "phase.txt")
        _ = self.git(self.second, "commit", "-q", "-m", "phase work")
        self.assertEqual(phase_reservation.changed_since_baseline(self.second, baseline), ["phase.txt", "target.txt"])
        self.assertEqual(phase_reservation.changed_since_baseline(self.second, baseline, target="refs/heads/main"),
                         ["phase.txt"])

    def reopened_phase(self, count: int, *, on_main: bool) -> phase_reservation.OpenPhase:
        """A phase with a released reservation and an old baseline, and `count` long paths since that baseline."""
        phase = next(each for each in self.phases({"1": self.first}) if each.phase == "1")
        baseline = self.git(self.first, "rev-parse", "HEAD")
        _ = (phase.directory / phase_reservation.BASELINE_FILE).write_text(baseline + "\n")
        writer = self.main if on_main else self.first
        folder = writer / "scripts" / "a_long_folder_name_that_fills_the_request"
        folder.mkdir(parents=True)
        for number in range(count):
            _ = (folder / f"a_file_with_a_long_name_{number:04}.txt").write_text("text\n")
        _ = self.git(writer, "add", "scripts")
        _ = self.git(writer, "commit", "-q", "-m", "many files")
        if on_main:
            _ = self.git(self.first, "merge", "-q", "--ff-only", "main")
            # Main changes one of the files again after the merge. That change is not the work of the phase.
            _ = (folder / "a_file_with_a_long_name_0000.txt").write_text("later\n")
            _ = self.git(self.main, "commit", "-q", "-a", "-m", "later work")
        _ = (self.first / "own.txt").write_text("own\n")
        _ = self.git(self.first, "add", "own.txt")
        _ = self.git(self.first, "commit", "-q", "-m", "phase work")
        _ = phase_reservation.enroll(phase.directory, "1", "board_ready")
        self.assertTrue(phase_reservation.record_active(
            phase.directory, phase_reservation.Acquisition("old", "c1", baseline)))
        # The phase belongs to both the many files and its own file.
        _ = (phase.directory / phase_reservation.FILES_FILE).write_text("own.txt\nscripts/\n")
        _ = (phase.directory.parent / "2" / phase_reservation.FILES_FILE).write_text("sibling.txt\n")
        return phase

    def record_again(self, *, target: str = "refs/heads/main", refuse: str = "",
                     sibling_checks: int = 0, board_answers: bool = True) -> tuple[int, str, list[list[str]]]:
        """Run record-active with a berth that has its real request limit; return the paths of each check.

        A sibling phase holds every path of the first `sibling_checks` checks."""
        from scripts.lib import berth_board

        checks: list[list[str]] = []
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def berth(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:2] != ["cargo-berth", "check"]:
                return original(command, **options)
            arguments = command[2:-1]
            if arguments[0] == "--reservation":
                self.assertEqual(arguments[1], "new")
                arguments = arguments[2:]
            else:
                self.assertLessEqual(len(checks), sibling_checks, "a later check must name the reservation of the phase")
            checks.append(arguments)
            request = json.dumps([{"kind": "file", "path": path} for path in arguments], separators=(",", ":"))
            if len(request) > 16 * 1024:
                return subprocess.CompletedProcess(command, 1, json.dumps(
                    {"status": "ledger_unreadable", "message": "the record is too large"}), "")
            if refuse in arguments:
                return subprocess.CompletedProcess(command, 1, json.dumps(
                    {"status": "blocked_by_overlap", "message": f"{refuse} is held"}), "")
            holder, mapping = (("sibling", phase_reservation.LEFT_UNMAPPED) if len(checks) <= sibling_checks
                               else ("new", "published"))
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "status": phase_reservation.CLEAR, "payload": {"data": {"acquisition": {
                    "reservation_id": holder, "coordination_run_id": "c2", "phase_start_head": "head",
                    "session_mapping_publication": {"status": mapping}}}}}), "")

        board = berth_board.Board((berth_board.Reservation("old", target, self.first, "refs/heads/reservation-home",
                                                         ("own.txt",), "released", "clear"),))
        errors = io.StringIO()
        with (mock.patch.object(phase_reservation, "lifecycle", return_value="released"),
              mock.patch.object(berth_board, "read_board",
                                return_value=board if board_answers else berth_board.BoardUnavailable("timed out")),
              mock.patch.object(subprocess, "run", side_effect=berth),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors)):
            code = phase_reservation.main(["record-active", "--session-dir", str(self.session),
                                           "--phase", "1", "--repo", str(self.first)])
        return code, errors.getvalue(), checks

    def recorded(self, phase: phase_reservation.OpenPhase) -> object:
        state = phase_reservation.read_state(phase.directory)
        return cast(dict[str, object], state["active_phase_reservation"])["reservation_id"]

    def test_a_phase_that_opens_again_checks_only_its_own_paths(self) -> None:
        # List 6215: the paths of main since an old baseline made a request above the limit of berth.
        phase = self.reopened_phase(300, on_main=True)
        code, errors, checks = self.record_again()
        self.assertEqual((code, checks), (0, [["own.txt"]]), errors)
        self.assertEqual(self.recorded(phase), "new")

    def test_a_target_that_git_cannot_read_drops_no_path(self) -> None:
        phase = self.reopened_phase(300, on_main=True)
        code, errors, checks = self.record_again(target="refs/heads/absent")
        self.assertEqual(code, 0, errors)
        self.assertEqual(len({path for paths in checks for path in paths}), 301)
        self.assertIn("refs/heads/absent", errors)
        self.assertEqual(self.recorded(phase), "new")

    def test_many_own_paths_go_in_several_checks_of_one_reservation(self) -> None:
        phase = self.reopened_phase(300, on_main=False)
        code, errors, checks = self.record_again()
        self.assertEqual(code, 0, errors)
        self.assertGreater(len(checks), 1)
        paths = [path for part in checks for path in part]
        self.assertEqual((len(paths), len(set(paths))), (301, 301))
        self.assertEqual(self.recorded(phase), "new")

    def test_a_refusal_of_one_check_refuses_all(self) -> None:
        phase = self.reopened_phase(300, on_main=False)
        last = "scripts/a_long_folder_name_that_fills_the_request/a_file_with_a_long_name_0299.txt"
        code, errors, checks = self.record_again(refuse=last)
        self.assertEqual(code, 1)
        self.assertGreater(len(checks), 1)
        self.assertIn(f"{last} is held", errors)
        self.assertEqual(self.recorded(phase), "old")

    def test_a_check_after_the_paths_of_a_sibling_does_not_continue_its_reservation(self) -> None:
        # List 6215: the old code sent the next part with `--reservation sibling`, so the sibling got those paths.
        phase = self.reopened_phase(300, on_main=False)
        code, errors, checks = self.record_again(sibling_checks=1)
        self.assertEqual(code, 0, errors)
        self.assertGreater(len(checks), 2)
        self.assertEqual(self.recorded(phase), "new")

    def test_a_refusal_of_a_later_check_names_the_reservation_that_stays(self) -> None:
        # List 6215: the old refusal gave only the message of berth, so nobody knew which reservation held paths.
        _ = self.reopened_phase(300, on_main=False)
        last = "scripts/a_long_folder_name_that_fills_the_request/a_file_with_a_long_name_0299.txt"
        code, errors, _ = self.record_again(refuse=last)
        self.assertEqual(code, 1)
        self.assertIn(f"{last} is held (reservation new stays with the paths of the earlier checks)", errors)

    def test_several_checks_keep_the_default_answers_of_each(self) -> None:
        held = phase_reservation.Acquisition("r1", "c1", "head")
        first = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, answered=("h1", "h2"))
        for status in (phase_reservation.CLEAR, "blocked_by_overlap"):
            later = phase_reservation.CheckAnswer(status, "", held, answered=("h2", "h3"))
            with (self.subTest(status=status),
                  mock.patch.object(phase_reservation, "_check_parts", return_value=[["a"], ["b"]]),
                  mock.patch.object(phase_reservation, "_check_berth", side_effect=[first, later])):
                answer = phase_reservation.check(self.first, ["a", "b"], "")
                self.assertEqual((answer.status, sorted(answer.answered)), (status, ["h1", "h2", "h3"]))

    def test_the_check_after_a_claim_keeps_its_default_answers(self) -> None:
        phase = next(each for each in self.phases({"1": self.first}) if each.phase == "1")
        _ = phase_reservation.enroll(phase.directory, phase.phase, "board_ready")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        claimed = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, answered=("h1",), after=("h2",))
        checked = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held)
        with (mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=True),
              mock.patch.object(phase_reservation, "_claim_work", return_value=claimed),
              mock.patch.object(phase_reservation, "phase_check", return_value=checked)):
            answer = phase_reservation.check_phase_edit(self.first, ["a"], "director", phase, [phase])
            self.assertEqual((answer.answered, answer.after), (("h1",), ("h2",)))
            answer = phase_reservation.check_adhoc_edit(self.session, self.second, ["a"], "director")
            self.assertEqual((answer.answered, answer.after), (("h1",), ("h2",)))

    def test_claim_names_the_order_that_the_director_did_not_ask_for(self) -> None:
        from scripts.lib import berth_board

        first, second = "01a25692-9bbe-7182-b112-729e2bd6d7a8", "01a27284-a231-7fd2-a3b5-d05367b9e9d7"
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        awaiting = (directory / phase_reservation.STATE_FILE).read_text()
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        overlap = (phase_reservation.CheckAnswer("answered", "", None), {"blockers": [first, second]})
        held = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", phase_reservation.Acquisition(
            "r1", "c1", phase_reservation.commit_id(self.first, "HEAD")))
        refused = phase_reservation.CheckAnswer("ordering_cycle", "", None)
        active = "phase reservation: Active, reservation r1\n"

        def notice(holders: str) -> str:
            return (f"phase reservation: Other work also holds these files. first.txt: held by {holders}. The claim recorded that "
                    + "this work merges after these holders. Continue your work. Decide the order if this is wrong. "
                    + "Use `cargo-berth claim --reservation`, with `--replace` for an order after a holder.\n")

        for order, retry, expected in (
                ([], held, (0, notice(f"reservation {first} and reservation {second}") + active)),
                (["--before", first], held, (0, notice(f"reservation {second}") + active)),
                (["--before", first, "--after", second], held, (0, active)),
                ([], refused, (1, ""))):
            _ = (directory / phase_reservation.STATE_FILE).write_text(awaiting)
            with (self.subTest(order=order, retry=retry.status), contextlib.redirect_stdout(io.StringIO()) as output,
                  contextlib.redirect_stderr(io.StringIO()),
                  mock.patch.object(berth_board, "read_board", return_value=berth_board.BoardUnavailable("timed out")),
                  mock.patch.object(phase_reservation, "_run_claim", side_effect=[overlap, (retry, {})])):
                code = phase_reservation.main(["claim", "--session-dir", str(self.session), "--phase", "1",
                                               "--repo", str(self.first), *order])
                self.assertEqual((code, output.getvalue()), expected)

    def test_claim_prints_an_alert_that_only_its_first_answer_has(self) -> None:
        # List 6465: cargo-berth gives this alert one time in 24 hours, so a second claim does not have it.
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        awaiting = (directory / phase_reservation.STATE_FILE).read_text()
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        first = {"status": "answered", "payload": {
            "kind": "claim", "data": {"status": "answered", "blockers": [holder]}, "alerts": [{"kind": "holder_unread", "data": {
                "worktree": "/worktrees/hana/unit-b", "reservations": [holder], "failure": "Permission denied"}}]}}
        claimed = {"status": "claimed", "payload": {"kind": "claim", "data": {
            "reservation_id": "r1", "coordination_run_id": "c1", "session_mapping_publication": {"status": "published"}}}}
        unread = {"status": "holder_unread", "message": "The worktree moved.", "blocked_by": [holder],
                  "payload": {"kind": "no_facts"}}
        text = ("cargo-berth alert: cargo-berth cannot read the worktree /worktrees/hana/unit-b: Permission denied. The files "
                + "that this worktree changed but did not reserve have no protection. Send this alert to your showrunner.\n")
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        for retry, code, refusal in ((claimed, 0, ""), (unread, 1, (
                "phase reservation: cargo-berth claim answered claim_refused: cargo-berth returned holder_unread. The worktree "
                + f"moved. Open reservations of that worktree: {holder}. Overlapping holders are {holder}.\n"))):
            answers = iter((first, retry))

            def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                if command[:2] != ["cargo-berth", "claim"]:
                    return original(command, **options)
                return subprocess.CompletedProcess(command, 0, json.dumps(next(answers)), "")

            _ = (directory / phase_reservation.STATE_FILE).write_text(awaiting)
            with self.subTest(code=code), mock.patch.object(subprocess, "run", side_effect=run):
                self.assertEqual(self.claim("1", self.first), (code, refusal + text))

    def test_claim_with_many_holders_gives_a_short_notice(self) -> None:
        from scripts.berth import holders
        from scripts.lib import berth_board

        held_by = {"crates/hana/src/tool/geometry.rs": range(20), "docs/hana/hana-organon-design.md": range(15, 24),
                   "crates/hana/src/tool/mod.rs": range(22, 25), "docs/hana/one.md": range(24, 25)}
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("".join(f"{path}\n" for path in held_by))
        names = [f"01a25692-9bbe-7182-b112-{number:012d}" for number in range(25)]
        entries: list[berth_board.Reservation] = []
        for number, name in enumerate(names):
            scopes = tuple(f"file:{path}" for path, numbers in held_by.items() if number in numbers)
            entries.append(berth_board.Reservation(
                name, "main", Path(f"/tmp/worktrees/hana/unit-{number}/home"), f"refs/heads/unit-{number}", scopes, "active",
                "blocking", merge_extent=berth_board.MergeProtected(scopes)))
        held = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", phase_reservation.Acquisition(
            "r1", "c1", phase_reservation.commit_id(self.first, "HEAD")))
        overlap = (phase_reservation.CheckAnswer("answered", "", None), {"blockers": names})
        with (contextlib.redirect_stdout(io.StringIO()) as output,
              mock.patch.object(berth_board, "read_board", return_value=berth_board.Board(tuple(entries))),
              mock.patch.object(phase_reservation, "_run_claim", side_effect=[overlap, (held, {})])):
            self.assertEqual(phase_reservation.main(["claim", "--session-dir", str(self.session), "--phase", "1",
                                                     "--repo", str(self.first)]), 0)
        notice = output.getvalue().splitlines()[0]
        self.assertEqual(notice, (
            "phase reservation: Other work also holds these files: crates/hana/src/tool/geometry.rs (20 holders), "
            + "docs/hana/hana-organon-design.md (9 holders), crates/hana/src/tool/mod.rs (3 holders), docs/hana/one.md (1 holder). "
            + "The claim recorded that this work merges after these holders. Continue your work. Decide the order if this is "
            + "wrong. Use `cargo-berth claim --reservation`, with `--replace` for an order after a holder. "
            + holders.show_holders([self.first])))
        self.assertLessEqual(len(notice), holders.notice_limit())

    def test_record_active_names_the_order_of_a_default_answer(self) -> None:
        from scripts.lib import berth_board

        directory = phase_reservation.phase_directory(self.session, "1")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, answered=("h1",))
        notice = "held by reservation h1. The default answer of this repository recorded that the first ready checkpoint"
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        _ = (self.first / "first.txt").write_text("first touch\n")
        with (contextlib.redirect_stdout(io.StringIO()) as output,
              mock.patch.object(berth_board, "read_board", return_value=berth_board.BoardUnavailable("timed out")),
              mock.patch.object(phase_reservation, "check", return_value=answer)):
            self.assertEqual(phase_reservation.main(["record-active", "--session-dir", str(self.session), "--phase", "1",
                                                    "--repo", str(self.first)]), 0)
        self.assertEqual(output.getvalue().count(notice), 1)
        self.assertNotIn("Tell your unit director", output.getvalue())

    def test_a_phase_whose_commits_the_target_has_says_so(self) -> None:
        # List 6215: the old code said that nothing of the phase changed since its baseline.
        phase = self.reopened_phase(1, on_main=False)
        _ = self.git(self.main, "merge", "-q", "--ff-only", self.git(self.first, "rev-parse", "HEAD"))
        code, errors, checks = self.record_again()
        self.assertEqual((code, checks), (1, []), errors)
        self.assertIn("the merge target already has every change of this phase to its paths since its baseline", errors)
        self.assertNotIn("nothing of this phase changed", errors)
        self.assertEqual(self.recorded(phase), "old")

    def test_a_phase_checks_every_path_while_the_board_is_unavailable(self) -> None:
        # List 6219: the old code took the production branch, and left out paths that the real target can lack.
        phase = self.reopened_phase(1, on_main=True)
        with mock.patch.object(phase_reservation, "_claim_target", return_value=["--target", "main"]):
            code, errors, checks = self.record_again(board_answers=False)
        self.assertEqual(code, 0, errors)
        self.assertEqual({path for paths in checks for path in paths}, {
            "own.txt", "scripts/a_long_folder_name_that_fills_the_request/a_file_with_a_long_name_0000.txt"})
        self.assertEqual(self.recorded(phase), "new")

    def test_the_target_of_a_phase_with_no_reservation_is_the_production_merge_branch(self) -> None:
        from scripts.lib import berth_board

        phase = next(each for each in self.phases({}) if each.phase == "1")
        with (mock.patch.object(berth_board, "read_board", return_value=berth_board.Board(())),
              mock.patch.object(phase_reservation, "_claim_target", return_value=["--target", "production"])):
            self.assertEqual(phase_reservation._phase_target(self.first, phase, ""), "production")  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(berth_board, "read_board", return_value=berth_board.BoardUnavailable("no board")),
              mock.patch.object(phase_reservation, "_claim_target", return_value=[])):
            self.assertEqual(phase_reservation._phase_target(self.first, phase, ""), "")  # pyright: ignore[reportPrivateUsage]

    def test_claim_records_the_model_worktree(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "2")
        self.assertEqual(self.claim("2", self.second), (0, ""))
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(self.second) + "\n")

    def record_legacy_work(self) -> tuple[Path, str]:
        state_file = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(state_file.read_text()))
        state["open_phases"] = [{"id": name, "instance_id": f"work-{name}", "status": "active"}
                               for name in ("1", "2")]
        _ = state_file.write_text(json.dumps(state))
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name("former-session", "1"))
        head = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", head)))
        phase_reservation.committed(directory, head, repo=self.first)
        return directory, head

    def test_claim_uses_the_open_legacy_group_in_the_same_checkout(self) -> None:
        _ = self.record_legacy_work()
        self.assertEqual(self.claim("2", self.first), (0, ""))
        self.assertEqual(work_name.read_work_name(phase_reservation.phase_directory(self.session, "2")),
                         work_name.legacy_work_name("former-session", "work-2"))

    def test_claim_skips_a_sibling_with_two_legacy_keys_and_no_base_key(self) -> None:
        from scripts.lib import berth_board

        state_file = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(state_file.read_text()))
        state["open_phases"] = [{"id": name, "instance_id": name, "status": "active"} for name in ("1", "2")]
        _ = state_file.write_text(json.dumps(state))
        sibling = self.record_legacy_mapping(work_name.legacy_work_name("former-session", "1"),
                                             work_name.legacy_work_name("other-session", "1"))
        with self.assertRaisesRegex(phase_reservation.StateRefused, "several keys"):
            _ = phase_reservation.read_phase_work_name(sibling, "fixture-session")
        with mock.patch.object(berth_board, "read_board", return_value=berth_board.Board(())):
            self.assertEqual(self.claim("2", self.first), (0, ""))
        self.assertTrue(work_name.has_start_time(work_name.read_work_name(
            phase_reservation.phase_directory(self.session, "2"))))

    def test_claim_uses_a_start_time_after_the_legacy_work_is_released(self) -> None:
        directory, checkpoint = self.record_legacy_work()
        self.assertTrue(phase_reservation.clear(directory, released=checkpoint, repo=self.first))
        self.assertTrue(work_name.read_work_name(directory))
        self.assertEqual(self.claim("2", self.first), (0, ""))
        self.assertTrue(work_name.has_start_time(work_name.read_work_name(
            phase_reservation.phase_directory(self.session, "2"))))

    def test_claim_uses_a_start_time_in_a_second_checkout(self) -> None:
        _ = self.record_legacy_work()
        self.assertEqual(self.claim("2", self.second), (0, ""))
        self.assertTrue(work_name.has_start_time(work_name.read_work_name(
            phase_reservation.phase_directory(self.session, "2"))))

    def test_claim_uses_the_production_merge_branch(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        doc = self.main / "reservation-production.md"
        _ = doc.write_text("# Production — reservation\n")
        _ = fixture_member("showrunner", name="reservation", doc=staff.LiveDoc("natedev", doc))
        _ = subprocess.run(["git", "-C", str(self.main), "switch", "-qc", "fixture-integration"],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        requests: list[list[str]] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:2] != ["cargo-berth", "claim"]:
                return original(command, **options)
            requests.append(command)
            environment = cast(dict[str, str], options["env"])
            self.assertEqual(environment[work_name.SESSION_ENVIRONMENT], work_name.read_work_name(directory))
            self.assertTrue(work_name.has_start_time(work_name.read_work_name(directory)))
            answer = {"status": "claimed", "payload": {"kind": "claim", "data": {
                "reservation_id": "r1", "coordination_run_id": "c1", "session_mapping_publication": {
                    "status": "published"}}}}
            return subprocess.CompletedProcess(command, 0, json.dumps(answer), "")

        with mock.patch.object(subprocess, "run", side_effect=run):
            self.assertEqual(self.claim("1", self.first), (0, ""))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][2:4], ["--target", "fixture-integration"])
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def production_document(self) -> tuple[Path, str]:
        """A document whose merge checkout is on production-b, and its text. The branch production-a also exists."""
        for branch in ("production-a", "production-b"):
            _ = self.git(self.main, "worktree", "add", "-q", "-b", branch, str(self.case / f"{branch}-folder"))
        doc = self.main / "reservation-production.md"
        text = f"- **{MERGE_CHECKOUT_FIELD}:** `{self.case / 'production-b-folder'}`\n"
        _ = doc.write_text(text)
        _ = fixture_member("showrunner", name="reservation", doc=staff.LiveDoc("natedev", doc))
        return doc, text

    def assert_claim_and_release_target(self, branch: str) -> None:
        from scripts.lib import berth_board

        phase, = phase_reservation.open_phases(self.session)
        _ = phase_reservation.enroll(phase.directory, "1", "board_ready")
        _ = (phase.directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", phase_reservation.Acquisition(
            "r1", "c1", phase_reservation.commit_id(self.first, "HEAD")))
        with (mock.patch.object(berth_board, "read_board", return_value=berth_board.Board(())),
              mock.patch.object(phase_reservation, "_run_claim", return_value=(answer, {})) as request):
            target = phase_reservation._phase_target(self.first, phase, "")  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(self.claim("1", self.first), (0, ""))
        command = cast(list[str], request.call_args.args[-1])
        self.assertEqual(command[2:4], ["--target", branch])
        self.assertEqual(target, branch)

    def test_the_target_is_the_branch_of_the_merge_checkout_of_another_production(self) -> None:
        # List 6314: production A merges into the integration worktree of production B.
        _ = self.production_document()
        self.assert_claim_and_release_target("production-b")

    def test_the_target_is_the_branch_point_of_a_child_production(self) -> None:
        # List 6314: the parent merges the units of the child production into its own branch.
        doc, text = self.production_document()
        _ = doc.write_text(text + "- **Branch point:** `refs/heads/production-a` — the parent merges the units\n")
        self.assert_claim_and_release_target("production-a")

    def test_the_branch_point_does_not_change_other_targets(self) -> None:
        doc, text = self.production_document()
        other = self.case / "other-repository"
        _ = self.git(self.main, "clone", "-q", "--branch", "production-a", str(self.main), str(other))
        _ = self.git(self.main, "tag", "only-a-tag")
        phase, = phase_reservation.open_phases(self.session)
        for name, fields, root, expected in (
            ("style production", "- **Kind:** style\n- **Branch point:** production-a\n", self.first, "production-b"),
            ("no local branch", "- **Branch point:** only-a-tag\n", self.first, "production-b"),
            ("empty line", "- **Branch point:**\n", self.first, "production-b"),
            ("different repository", "- **Branch point:** production-a\n", other, ""),
        ):
            with self.subTest(name):
                _ = doc.write_text(text + fields)
                target = phase_reservation._production_target(root, phase.directory)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(target, expected)

    def claim_after_default_answer(self, holders: list[str], response: dict[str, object], *,
                                   exit_code: int, held: str = "", order: tuple[str, ...] = (),
                                   expected: tuple[str, ...] | None = None, reason: str = "",
                                   refuse: bool = False, blocked: bool = False) -> tuple[int, str, str]:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("first file.txt\n")
        baseline = phase_reservation.commit_id(self.first, "HEAD")
        claim = ["cargo-berth", "claim", "--head", baseline, "--path", "file:first file.txt"]
        why = reason or f"reservation phase 1 integrates after {', '.join(holders)}."
        retry = [*claim, *(expected or tuple(word for holder in holders for word in ("--after", holder))),
                 "--overlap-why", why, "--json"]
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        requests: list[list[str]] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:2] != ["cargo-berth", "claim"]:
                return original(command, **options)
            requests.append(command)
            environment = cast(dict[str, str], options["env"])
            self.assertEqual(options["cwd"], self.first)
            self.assertEqual(environment[work_name.SESSION_ENVIRONMENT], work_name.read_work_name(directory))
            if len(requests) == 1:
                if blocked:
                    refusal: dict[str, object] = {
                        "output_contract_version": 6, "verb": "claim", "status": "blocked_by_overlap",
                        "exit_code": 1, "reservations": [], "blocked_by": holders, "message": "Overlap.",
                        "payload": {"kind": "claim", "data": {"status": "blocked",
                            "conflicts": [{"reservation_id": holder} for holder in holders]}}}
                    return subprocess.CompletedProcess(command, 1, json.dumps(refusal), "")
                data: dict[str, object] = {"blockers": holders}
                if held:
                    data["reservation_id"] = held
                answer: dict[str, object] = {"status": "answered", "blocked_by": [], "message": "No reservation was acquired.",
                    "payload": {"kind": "claim", "data": data}}
                return subprocess.CompletedProcess(command, 0, json.dumps(answer), "")
            return subprocess.CompletedProcess(command, exit_code, json.dumps(response), "")

        with mock.patch.object(subprocess, "run", side_effect=run):
            code, error = self.claim("1", self.first, *order)
        self.assertEqual(requests, [[*claim, "--json"]] if refuse else [[*claim, "--json"], retry])
        key = work_name.read_work_name(directory)
        command_line = f"cd {shlex.quote(str(self.first))} && CARGO_BERTH_SESSION_ID={shlex.quote(key)} {shlex.join(retry)}"
        return code, error, command_line

    def test_claim_before_one_holder(self) -> None:
        self.check_claim_before_one_holder(blocked=False)

    def test_claim_before_one_holder_without_a_default_answer(self) -> None:
        self.check_claim_before_one_holder(blocked=True)

    def check_claim_before_one_holder(self, *, blocked: bool) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        order = ("--before", holder)
        response: dict[str, object] = {"status": "claimed", "payload": {"kind": "claim", "data": {
            "reservation_id": "r1", "coordination_run_id": "c1", "session_mapping_publication": {"status": "published"}}}}
        code, error, _ = self.claim_after_default_answer(
            [holder], response, exit_code=0, blocked=blocked, order=order, expected=order,
            reason=f"reservation phase 1 integrates before {holder}.")
        self.assertEqual((code, error), (0, ""))
        directory = phase_reservation.phase_directory(self.session, "1")
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def test_blocked_claim_without_an_order_does_not_retry(self) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        code, error, _ = self.claim_after_default_answer([holder], {}, exit_code=1, blocked=True, refuse=True)
        self.assertEqual(code, 1)
        self.assertIn("blocked_by_overlap", error)

    def test_a_claim_that_must_record_no_order_refuses_an_overlap(self) -> None:
        # List 6006: after a read, the check must not put this work after the holder.
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        claim = functools.partial(phase_reservation._claim_work, may_order=False)  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(phase_reservation, "_claim_work", claim):
            code, error, _ = self.claim_after_default_answer([holder], {}, exit_code=1, refuse=True)
        self.assertEqual(code, 1)
        self.assertIn(f"order_needed: Overlapping holders are {holder}.", error)

    def test_active_phase_refuses_an_order(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        acquisition = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        output = io.StringIO()
        args = ["claim", "--session-dir", str(self.session), "--phase", "1", "--repo", str(self.first),
                "--before", "01a25692-9bbe-7182-b112-729e2bd6d7a8"]
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition, "published")
        with mock.patch.object(phase_reservation, "_run_claim", return_value=(answer, {})) as claim, \
                contextlib.redirect_stdout(output):
            self.assertEqual(phase_reservation.main(args), 0)
        claim.assert_called_once()
        self.assertIn("no holder overlaps", output.getvalue())
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        before = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        after = "01a27284-a231-7fd2-a3b5-d05367b9e9d7"
        order = ("--before", before, "--after", after)
        files = directory / phase_reservation.FILES_FILE
        _ = files.write_text("first.txt\nfolder/\nsecond file.txt\n")
        with mock.patch.object(phase_reservation, "_run_claim") as retry:
            code, error = self.claim("1", self.first, *order)
            self.assertEqual(code, 1)
            self.assertIn("order was not recorded because the phase has state active", error)
            self.assertIn("phase worker's session", error)
            self.assertIn(str(self.first), error)
            self.assertIn("director session gets session_worktree_mismatch", error)
            self.assertIn("Add the overlapping file if the command does not name it.", error)
            command = ["cargo-berth", "claim", "--reservation", "r1", *order, "--overlap-why",
                       f"reservation phase 1 integrates before {before} and after {after}."]
            self.assertEqual(shlex.split(error.splitlines()[-1]),
                             [*command, "--path", "file:first.txt", "--path", "file:second file.txt"])
            _ = files.write_text("folder/\n")
            code, error = self.claim("1", self.first, *order)
            self.assertEqual(code, 1)
            self.assertIn("Replace PATH with the overlapping file", error)
            self.assertEqual(shlex.split(error.splitlines()[-1]), [*command, "PATH"])
            phase_reservation.committed(directory, phase_reservation.commit_id(self.first, "HEAD"))
            code, error = self.claim("1", self.first, *order)
            self.assertEqual(code, 1)
            self.assertEqual(error, "phase reservation: the order was not recorded because the phase has state "
                             + phase_reservation.PENDING + "\n")
        retry.assert_not_called()

    def test_a_moved_unit_gets_the_order_command_for_an_active_second_phase(self) -> None:
        # List 5699: the work folders are beside the run folder, so the run folder is not two levels up.
        root = self.case / "session"
        run = root / "worktree-27" / session_folder.UNIT
        run.mkdir(parents=True)
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)})))
        state = cast(dict[str, object], json.loads((self.session / plan_history.STATE_FILENAME).read_text()))
        state["open_phases"] = [{"id": name, "instance_id": name, "status": "active"} for name in ("1", "2")]
        _ = (run / plan_history.STATE_FILENAME).write_text(json.dumps(state))
        self.session = run
        directory = phase_reservation.phase_directory(run, "2")
        self.assertEqual(directory.parent, run.parent)
        _ = phase_reservation.enroll(directory, "2", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("second.txt\n")
        held = phase_reservation.Acquisition("r2", "c2", phase_reservation.commit_id(self.second, "HEAD"))
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, "published")
        with mock.patch.object(phase_reservation, "_run_claim", return_value=(answer, {})):
            self.assertEqual(self.claim("2", self.second), (0, ""))
        holder = "01a225e2-5ff8-7663-90a4-a4f7e31acead"
        code, error = self.claim("2", self.second, "--before", holder)
        self.assertEqual(code, 1)
        self.assertEqual(shlex.split(error.splitlines()[-1]), [
            "cargo-berth", "claim", "--reservation", "r2", "--before", holder, "--overlap-why",
            f"reservation phase 2 integrates before {holder}.", "--path", "file:second.txt"])

    def test_order_requires_files_and_a_new_reservation(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        order = ("--after", "01a25692-9bbe-7182-b112-729e2bd6d7a8")
        _ = (directory / phase_reservation.FILES_FILE).write_text("folder/\n")
        code, error = self.claim("1", self.first, *order)
        self.assertEqual(code, 1)
        self.assertIn("no files", error)
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        with mock.patch.object(phase_reservation, "_held_acquisition", return_value=held):
            code, error = self.claim("1", self.first, *order)
        self.assertEqual(code, 1)
        self.assertIn("already holds", error)
        self.assertNotIn("overlapping file", error)
        self.assertEqual(shlex.split(error.splitlines()[-1]), [
            "cargo-berth", "claim", "--reservation", "r1", *order, "--overlap-why",
            f"reservation phase 1 integrates after {order[1]}.", "--path", "file:first.txt"])
        answer = phase_reservation.CheckAnswer(phase_reservation.UNCONFIGURED, "", None)
        with mock.patch.object(phase_reservation, "_run_claim", return_value=(answer, {})):
            code, error = self.claim("1", self.first, *order)
        self.assertEqual(code, 1)
        self.assertIn("order was not recorded", error)
        self.assertIn(phase_reservation.UNCONFIGURED, error)

    def test_claim_refuses_a_nonholder_before_retry(self) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        wrong = "01a27284-a231-7fd2-a3b5-d05367b9e9d7"
        code, error, _ = self.claim_after_default_answer(
            [holder], {}, exit_code=1, order=("--after", wrong), refuse=True)
        self.assertEqual(code, 1)
        self.assertIn("claim_refused", error)
        self.assertIn(wrong, error)
        self.assertIn(holder, error)

    def test_claim_refuses_both_orders_before_berth(self) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        with mock.patch.object(subprocess, "run") as run:
            code, error = self.claim("1", self.first, "--before", holder, "--after", holder)
        run.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn(holder, error)

    def test_claim_after_default_answer_records_the_ordered_acquisition(self) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        response: dict[str, object] = {"status": "claimed", "payload": {"kind": "claim", "data": {
            "reservation_id": "r1", "coordination_run_id": "c1", "session_mapping_publication": {"status": "published"}}}}
        code, error, _ = self.claim_after_default_answer([holder], response, exit_code=0)
        self.assertEqual((code, error), (0, ""))
        state = phase_reservation.read_state(phase_reservation.phase_directory(self.session, "1"))
        self.assertEqual(state, {"kind": phase_reservation.ACTIVE, "active_phase_reservation": {
            "phase": "1", "reservation_id": "r1", "coordination_run_id": "c1",
            "phase_start_head": phase_reservation.commit_id(self.first, "HEAD")}})

    def test_claim_conflicting_live_order_names_the_edge_and_replace_command(self) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        owned = "01a27284-a231-7fd2-a3b5-d05367b9e9d7"
        edge = "01a256ab-18a4-7332-ae50-43890d151964"
        response: dict[str, object] = {"status": "contradicts_live_ordering",
            "message": "The request contradicts a live order.", "payload": {"kind": "claim",
                "data": {"status": "contradicts_live_ordering", "contradicted": [
                    {"holder": holder, "edge_id": edge, "reservation_id": owned}]}}}
        second = "01a25692-9bbe-7182-b112-729e2bd6d7a9"
        third = "01a25692-9bbe-7182-b112-729e2bd6d7aa"
        order = ("--before", holder, "--after", second)
        code, error, retry = self.claim_after_default_answer(
            [holder, second, third], response, exit_code=1, order=order, expected=(*order, "--after", third),
            reason=f"reservation phase 1 integrates before {holder} and after {second}, {third}.")
        self.assertEqual(code, 1)
        command = f"{retry.removesuffix(' --json')} --replace --json"
        self.assertIn(f"Overlapping holders are {holder}, {second}, {third}. Tell your showrunner. Run this only on its word: `{command}`.",
                      error)
        self.assertIn(f"Edge {edge} joins holder {holder} and reservation {owned}.", error)
        self.assertNotIn(f"`{retry}`", error)

    def test_claim_cycle_preserves_the_engine_path_and_names_the_ledger_repair(self) -> None:
        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        requester = "01a27284-a231-7fd2-a3b5-d05367b9e9d7"
        path = f"{holder} -> {requester} -> {holder}"
        message = f"The requested ordering would create cycle {path}. No ordering was recorded."
        response: dict[str, object] = {"status": "ordering_cycle", "message": message, "payload": {"kind": "no_facts"}}
        code, error, retry = self.claim_after_default_answer([holder], response, exit_code=3)
        self.assertEqual(code, 1)
        self.assertIn(message, error)
        prefix = retry.partition(" cargo-berth claim ")[0]
        command = f"{prefix} cargo-berth init --repair-ordering-cycle --json"
        self.assertIn(f"Overlapping holders are {holder}. Tell your showrunner. Run this only on its word: `{command}`.",
                      error)
        self.assertIn("Use this command only if the ledger already contains this cycle.", error)
        self.assertNotIn(retry, error)

    def test_claim_reservation_limit_names_own_live_reservations_and_release_command(self) -> None:
        from scripts.lib import berth_board

        holder = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        owned = "01a27284-a231-7fd2-a3b5-d05367b9e9d7"
        outstanding = "01a2747b-cf7e-7001-8c91-6677ecf84871"
        sibling = "01a2747b-cf7e-7002-8c91-6677ecf84871"
        rows = tuple(berth_board.Reservation(reservation, "main", root, "branch", ("first file.txt",),
                                           lifecycle, "blocking") for reservation, lifecycle, root in (
            (owned, "active", self.first), (outstanding, "outstanding", self.first),
            (sibling, "active", self.first), (holder, "active", self.second),
        ))
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.JOURNAL_FILE).write_text("".join(
            json.dumps({"op": "claim", "reservation_id": reservation, "actor": {"run": run}}) + "\n"
            for reservation, run in ((owned, "own-run"), (outstanding, "own-run"), (sibling, "other-run"),
                                     (holder, "own-run"))))
        message = "The configured maximum of 4 live reservations has been reached."
        response: dict[str, object] = {"status": "reservation_limit_reached", "message": message,
            "reservations": [], "payload": {"kind": "claim", "data": {"status": "reservation_limit_reached", "maximum": 4}}}
        with mock.patch.object(berth_board, "read_board", return_value=berth_board.Board(rows)):
            code, error, retry = self.claim_after_default_answer([holder], response, exit_code=1, held=owned)
        self.assertEqual(code, 1)
        self.assertIn(message, error)
        self.assertIn(f"This work holds {owned}, {outstanding}.", error)
        key = work_name.read_work_name(phase_reservation.phase_directory(self.session, "1"))
        self.assertIn(f"`cd {shlex.quote(str(self.first))} && CARGO_BERTH_SESSION_ID={shlex.quote(key)} "
                      + f"cargo-berth release {owned} --json`", error)
        self.assertNotIn(sibling, error)
        self.assertNotIn(retry, error)

    def test_other_claim_refusal_reports_the_message_and_holders(self) -> None:
        holders = ["01a25692-9bbe-7182-b112-729e2bd6d7a8", "01a27284-a231-7fd2-a3b5-d05367b9e9d7"]
        message = "The ledger could not be read."
        code, error, retry = self.claim_after_default_answer(holders, {"status": "ledger_unreadable", "message": message},
                                                            exit_code=1)
        self.assertEqual(code, 1)
        self.assertIn(f"cargo-berth returned ledger_unreadable. {message}", error)
        self.assertIn(f"Overlapping holders are {', '.join(holders)}.", error)
        self.assertNotIn(retry, error)
        state = phase_reservation.read_state(phase_reservation.phase_directory(self.session, "1"))
        self.assertEqual(state["kind"], phase_reservation.AWAITING_FIRST_TOUCH)

    def test_starts_of_one_unit_in_separate_runs_use_distinct_seconds(self) -> None:
        first_run = self.session
        second_run = first_run.with_name("second-run")
        second_run.mkdir()
        first_record = first_run / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(first_record.read_text()))
        state["open_phases"] = [{"id": "1", "status": "active", "started_at": 1796472787}]
        names: list[str] = []
        try:
            for run in (first_run, second_run):
                _ = (run / plan_history.STATE_FILENAME).write_text(json.dumps(state))
                self.session = run
                directory = phase_reservation.phase_directory(run, "1")
                _ = phase_reservation.enroll(directory, "1", "board_ready")
                self.assertEqual(self.claim("1", self.first), (0, ""))
                names.append(work_name.read_work_name(directory))
        finally:
            self.session = first_run
        self.assertEqual(names, ["reservation.2026-12-05.12:13:07", "reservation.2026-12-05.12:13:08"])

    def test_migrate_previews_then_saves_the_open_legacy_name(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        args = ["migrate-work-names", "--session-dir", str(self.session)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertIn(str(directory / work_name.WORK_NAME_FILE), output.getvalue())
        self.assertEqual(work_name.read_work_name(directory), "")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main([*args, "--apply"]), 0)
        self.assertTrue(work_name.read_work_name(directory))
        self.assertFalse(work_name.has_start_time(work_name.read_work_name(directory)))

    def test_migrate_uses_the_legacy_key_that_names_the_recorded_reservation(self) -> None:
        original = work_name.legacy_work_name("old-session", "1")
        old = original.replace("old-session", original)
        directory = self.record_legacy_mapping(old)
        args = ["migrate-work-names", "--session-dir", str(self.session), "--apply"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual(work_name.read_work_name(directory), old)

    def record_legacy_mapping(self, *keys: str) -> Path:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        head = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", head)))
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            key: {"reservation_id": "r1", "coordination_run_id": "c1"} for key in keys
        }}))
        self.assertEqual(work_name.read_work_name(directory), "")
        return directory

    def test_first_edit_ignores_another_sessions_bare_key(self) -> None:
        key = "fix211.2026-12-14.12:13:07"
        directory = self.record_legacy_mapping(key, "trunk-director")
        self.assertEqual(phase_reservation.read_phase_work_name(directory, "fix211-session"), key)
        hook = Path(__file__).resolve().parents[1] / "hooks" / "pre-tool-use-berth.py"
        decide = cast(Callable[[str], int], runpy.run_path(str(hook))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.first), "tool_input": {
            "command": "*** Begin Patch\n*** Add File: first.txt\n+first edit\n*** End Patch\n"}})
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", None)
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "fix211-session", "UNIT_RUN_DIR": str(self.session)}),
              mock.patch.object(phase_reservation, "check", return_value=answer) as check,
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(decide(payload), 0)
        self.assertEqual(output.getvalue(), "")
        check.assert_called_once_with(self.first, ["first.txt"], key)

    def test_migrate_ignores_another_sessions_bare_key(self) -> None:
        key = "fix211.2026-12-14.12:13:07"
        directory = self.record_legacy_mapping(key, "trunk-director")
        args = ["migrate-work-names", "--session-dir", str(self.session), "--apply"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual(work_name.read_work_name(directory), key)

    def test_recovered_name_keeps_the_callers_bare_key(self) -> None:
        base = "fix211-session"
        key = work_name.legacy_work_name("former-session", "1")
        directory = self.record_legacy_mapping(key, base, "trunk-director")
        self.assertEqual(phase_reservation.read_phase_work_name(directory, base), base)
        self.assertEqual(phase_reservation.read_phase_work_name(directory, base, preferred=key), key)

    def test_migrate_skips_a_missing_checkout_and_saves_the_next_phase(self) -> None:
        first, second = self.phases({"1": self.second, "2": self.first})
        for phase in (first, second):
            (phase.directory / work_name.WORK_NAME_FILE).unlink()
            _ = phase_reservation.enroll(phase.directory, phase.phase, "board_ready")
        head = phase_reservation.commit_id(self.second, "HEAD")
        self.assertTrue(phase_reservation.record_active(first.directory, phase_reservation.Acquisition("r1", "c1", head)))
        _ = subprocess.run(["git", "-C", str(self.main), "worktree", "remove", str(self.second)],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        args = ["migrate-work-names", "--session-dir", str(self.session), "--apply"]
        with (contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(phase_reservation.main(args), 0, errors.getvalue())
        self.assertEqual(output.getvalue().splitlines()[0], f"{first.directory}: skipped missing checkout {self.second}")
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(work_name.read_work_name(first.directory), "")
        self.assertTrue(work_name.read_work_name(second.directory))

    def test_migrate_reports_a_refused_phase_and_saves_its_sibling(self) -> None:
        first, second = self.phases({"1": self.first, "2": self.first})
        for phase in (first, second):
            (phase.directory / work_name.WORK_NAME_FILE).unlink()
            _ = phase_reservation.enroll(phase.directory, phase.phase, "board_ready")
        head = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(first.directory, phase_reservation.Acquisition("r1", "c1", head)))
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            name: {"reservation_id": "r1", "coordination_run_id": "c1"}
            for name in (work_name.legacy_work_name("old-session", "1"), "fix211.2026-12-14.12:13:07")
        }}))
        args = ["migrate-work-names", "--session-dir", str(self.session), "--apply"]
        with (contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(phase_reservation.main(args), 2)
        self.assertIn(f"{first.directory}: migration refused:", errors.getvalue())
        self.assertIn("several keys name reservation r1", errors.getvalue())
        self.assertEqual(work_name.read_work_name(first.directory), "")
        self.assertTrue(work_name.read_work_name(second.directory))

    def test_migrate_matches_a_bare_mapping_only_to_one_open_phase(self) -> None:
        from scripts.lib import berth_board

        recorder = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(recorder.read_text()))
        owner = staff.snapshot().by_id(staff.StaffId(str(state["owner_staff_id"])))
        assert owner is not None
        key = owner.current_session
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({
            "identities": {key: {"reservation_id": "r1", "coordination_run_id": "c1"}}}))
        board = berth_board.Board((berth_board.Reservation("r1", "main", self.first, "fixture", (),
                                                         "active", "blocking"),))
        first = phase_reservation.phase_directory(self.session, "1")
        second = phase_reservation.phase_directory(self.session, "2")
        staff_file = self.session / "staff.json"
        args = ["migrate-work-names", "--session-dir", str(self.session), "--staff-file", str(staff_file), "--apply"]
        for phases in (("1", "2"), ("1",)):
            with self.subTest(phases=phases):
                state["open_phases"] = [{"id": phase, "status": "active"} for phase in phases]
                _ = recorder.write_text(json.dumps(state))
                default_staff = self.session / "absent-staff.json"
                with (mock.patch.dict(os.environ, {"HOME": str(self.session), "STAFF_FILE": str(default_staff)}),
                      mock.patch.object(berth_board, "read_board", return_value=board),
                      contextlib.redirect_stdout(io.StringIO()) as output,
                      contextlib.redirect_stderr(io.StringIO()) as errors):
                    result = phase_reservation.main(args)
                if len(phases) > 1:
                    self.assertEqual(result, 2, errors.getvalue())
                    self.assertIn("unresolved legacy mapping", errors.getvalue())
                    self.assertEqual(output.getvalue(), "")
                    self.assertEqual(work_name.read_work_name(first), "")
                    self.assertEqual(work_name.read_work_name(second), "")
                else:
                    self.assertEqual(result, 0, errors.getvalue())
                    self.assertIn(str(first / work_name.WORK_NAME_FILE), output.getvalue())
                    self.assertEqual(work_name.read_work_name(first), key)

    def test_migrate_saves_a_verified_mapping_beside_an_ambiguous_bare_mapping(self) -> None:
        from scripts.lib import berth_board

        recorder = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(recorder.read_text()))
        owner = staff.snapshot().by_id(staff.StaffId(str(state["owner_staff_id"])))
        assert owner is not None
        phases = ("1", "2", "3")
        state["open_phases"] = [{"id": phase, "instance_id": f"instance-{phase}", "status": "active"} for phase in phases]
        _ = recorder.write_text(json.dumps(state))
        first, second, third = (phase_reservation.phase_directory(self.session, phase) for phase in phases)
        _ = phase_reservation.enroll(third, "3", "board_ready")
        head = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(third, phase_reservation.Acquisition("r3", "c3", head)))
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        verified = work_name.legacy_work_name(owner.current_session, "3")
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            owner.current_session: {"reservation_id": "r1", "coordination_run_id": "c1"},
            verified: {"reservation_id": "r3", "coordination_run_id": "c3"},
        }}))
        board = berth_board.Board((berth_board.Reservation("r1", "main", self.first, "fixture", (),
                                                         "active", "blocking"),))
        args = ["migrate-work-names", "--session-dir", str(self.session), "--apply"]
        with (mock.patch.object(berth_board, "read_board", return_value=board),
              contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(phase_reservation.main(args), 2)
        self.assertIn("unresolved legacy mapping", errors.getvalue())
        self.assertEqual([work_name.read_work_name(path) for path in (first, second, third)], ["", "", verified])

    def test_checkpoint_commands_use_each_name_in_a_shared_checkout(self) -> None:
        first, second = self.phases({"1": self.first, "2": self.first})
        names = (work_name.legacy_work_name("fixture-session", "1"), "reservation.2026-12-05.12:13:07")
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        seen: list[tuple[str, str, str]] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "cargo-berth":
                return original(command, **options)
            environment = cast(dict[str, str], options["env"])
            seen.append((command[1], command[-2], environment[work_name.SESSION_ENVIRONMENT]))
            if command[1] == "drift":
                self.assertEqual(command[2:4], ["--full", "--reservation"])
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(subprocess, "run", side_effect=run):
            for phase, name in zip((first, second), names, strict=True):
                _ = (phase.directory / work_name.WORK_NAME_FILE).write_text(name + "\n")
                for verb in ("drift", "release"):
                    with self.subTest(phase=phase.phase, verb=verb):
                        self.assertEqual(phase_reservation.main([verb, "--session-dir", str(self.session),
                            "--phase", phase.phase, "--repo", str(self.first), "--reservation", phase.phase]), 0)
        self.assertEqual(seen, [(verb, phase, name) for phase, name in zip(("1", "2"), names, strict=True)
                                for verb in ("drift", "release")])

    def test_release_passes_through_when_no_matching_checkpoint_can_be_saved(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        args = ["release", "--session-dir", str(self.session), "--phase", "1", "--repo", str(self.first),
                "--reservation", "r1"]
        head = phase_reservation.commit_id(self.first, "HEAD")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR_SESSION, "1"))
        inactive = phase_reservation.read_state(directory)
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", head)))
        active = phase_reservation.read_state(directory)
        phase_reservation.committed(directory, head, ticket="style-1", repo=self.first)
        held = phase_reservation.read_state(directory)
        other = {**active, "active_phase_reservation": {
            **cast(dict[str, object], active["active_phase_reservation"]), "reservation_id": "r2"}}
        pending = {**held, phase_reservation.PENDING_FIELD: {
            **cast(dict[str, object], held[phase_reservation.PENDING_FIELD]), "reservation_id": "r2"}}
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "cargo-berth":
                return original(command, **options)
            self.assertEqual(command, ["cargo-berth", "release", "r1", "--json"])
            return subprocess.CompletedProcess(command, 17)

        with (mock.patch.object(subprocess, "run", side_effect=run),
              mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.session / "history")})):
            for state in (inactive, other, pending, held, active):
                with self.subTest(state=state):
                    _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(state))
                    self.assertEqual(phase_reservation.main(args), 17)
                    self.assertEqual(phase_reservation.read_state(directory), state)
            with mock.patch.object(phase_reservation, "_recorded_open_checkpoint", return_value="b" * 40):
                self.assertEqual(phase_reservation.main(args), 17)
                self.assertEqual(phase_reservation.read_state(directory), active)

    def test_release_records_the_checkpoint_and_uses_the_saved_work_name(self) -> None:
        base = "cd13aad7-3e85-4039-9651-d439feab53a9"
        name = work_name.legacy_work_name(base, "114")
        home_pair = ("01a22d3a-1036-75c3-8b6c-de3f68272e63", "01a22d3a-1036-75c3-8b6c-de227b498d00")
        phase_pair = ("01a27284-a231-7fd2-a3b5-d05367b9e9d7", "01a27284-a231-7fd2-a3b5-d044579723dc")
        directory = phase_reservation.phase_directory(self.session, "114")
        _ = phase_reservation.enroll(directory, "114", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.second) + "\n")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name + "\n")
        head = phase_reservation.commit_id(self.second, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition(*phase_pair, head)))
        history = self.session / "history"
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(history)})))
        recorder = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(recorder.read_text()))
        fields = {"phase_id": "114", "phase_instance_id": "instance-114"}
        state["open_phases"] = [{"id": "114", "instance_id": "instance-114", "status": "active"}]
        _ = recorder.write_text(json.dumps(state))
        events = plan_history.run_events_path(self.session)
        events.parent.mkdir(parents=True)
        _ = events.write_text("".join(json.dumps(event) + "\n" for event in (
            {"event_type": "run_started"}, {"event_type": "phase_started", **fields},
            {"event_type": "checkpoint", "checkpoint_commit": head, **fields},
        )))
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            key: {"reservation_id": reservation, "coordination_run_id": run}
            for key, (reservation, run) in ((base, home_pair), (name, phase_pair))
        }}))
        self.assertEqual(phase_reservation.session_reservation(self.first, base), home_pair)
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        calls: list[list[str]] = []

        def run_command(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "cargo-berth":
                return original(command, **options)
            calls.append(command)
            root = cast(Path, options["cwd"])
            env = cast(dict[str, str], options["env"])
            self.assertEqual(root, self.second)
            self.assertEqual(env[work_name.SESSION_ENVIRONMENT], name)
            self.assertEqual(phase_reservation.session_reservation(root, env[work_name.SESSION_ENVIRONMENT]), phase_pair)
            if command[1] == "release":
                state = phase_reservation.read_state(directory)
                self.assertEqual(state["kind"], phase_reservation.PENDING)
                pending = cast(dict[str, object], state[phase_reservation.PENDING_FIELD])
                self.assertEqual(pending["checkpoint_commit"], head)
                if len(calls) == 2:
                    return subprocess.CompletedProcess(command, 17, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        args = ["--session-dir", str(self.session), "--phase", "114", "--repo", str(self.second),
                "--reservation", phase_pair[0]]
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": base, work_name.SESSION_ENVIRONMENT: base}),
              mock.patch.object(subprocess, "run", side_effect=run_command)):
            self.assertEqual(phase_reservation.main(["drift", *args]), 0)
            self.assertEqual(phase_reservation.main(["release", *args]), 17)
            self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.PENDING)
            self.assertEqual(phase_reservation.main(["release", *args]), 0)
        self.assertEqual(calls, [
            ["cargo-berth", "drift", "--full", "--reservation", phase_pair[0], "--json"],
            ["cargo-berth", "release", phase_pair[0], "--json"],
            ["cargo-berth", "release", phase_pair[0], "--json"],
        ])
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.PENDING)

    def test_acquisition_skips_a_gone_sibling_checkout(self) -> None:
        sibling, _ = self.gone_checkout_phase()
        directory = phase_reservation.phase_directory(self.session, "1")
        name = work_name.legacy_work_name(DIRECTOR_SESSION, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name + "\n")
        checkout = self.first
        baseline = phase_reservation.commit_id(checkout, "HEAD")
        acquisition = phase_reservation.Acquisition("wanted", "wanted-run", baseline)
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        sibling_key = work_name.legacy_work_name(DIRECTOR_SESSION, "2")
        mapped = {"reservation_id": acquisition.reservation_id, "coordination_run_id": acquisition.coordination_run_id}
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            name: mapped, sibling_key: mapped,
        }}))
        phase = phase_reservation.OpenPhase("1", directory, phase_reservation.KnownPhaseWorktree(checkout))
        phases = phase_reservation.open_phases(self.session)
        self.assertEqual([item.phase for item in phases], ["1", "2"])
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition, phase_reservation.LEFT_UNMAPPED)
        _ = (sibling / work_name.WORK_NAME_FILE).write_text(sibling_key)
        self.assertIsNone(phase_reservation.record_own_acquisition(answer, checkout, phases, DIRECTOR_SESSION, phase))
        _ = (sibling / phase_reservation.WORKTREE_FILE).write_text(str(self.second) + "\n")
        self.assertIsNone(phase_reservation.record_own_acquisition(
            answer, checkout, phase_reservation.open_phases(self.session), DIRECTOR_SESSION, phase))
        (sibling / work_name.WORK_NAME_FILE).unlink()
        self.assertEqual(phase_reservation.record_own_acquisition(answer, checkout, phases, DIRECTOR_SESSION, phase),
                         acquisition)

    def gone_checkout_phase(self) -> tuple[Path, Path]:
        _ = self.phases({"1": self.first, "2": self.second})
        directory = phase_reservation.phase_directory(self.session, "2")
        (directory / work_name.WORK_NAME_FILE).unlink()
        missing = self.second / "gone"
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(missing) + "\n")
        _ = phase_reservation.enroll(directory, "2", "board_ready")
        acquisition = phase_reservation.Acquisition("stale", "stale-run", phase_reservation.commit_id(self.first, "HEAD"))
        self.assertTrue(phase_reservation.record_active(directory, acquisition))
        return directory, missing

    def test_gone_checkout_names_commands_that_end_the_hold(self) -> None:
        directory, missing = self.gone_checkout_phase()
        active = phase_reservation.read_state(directory)
        head = phase_reservation.commit_id(self.first, "HEAD")
        state_path = self.session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(state_path.read_text()))
        state["open_phases"] = []
        _ = state_path.write_text(json.dumps(state))
        history = self.closed_phase_history("2", head)
        receipt = {"event_type": "merge_receipt", "phase_id": "2", "source_checkpoint": head, "merge_commit": head}
        _ = (history / "merge_receipts.jsonl").write_text(json.dumps(receipt) + "\n")
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        for status in ("released_without_checkpoint", "active"):
            with self.subTest(status=status):
                _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(active))
                lifecycle_record = {"status": status}
                board: dict[str, object] = {"reservation_id": "stale", "lifecycle": lifecycle_record}

                def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if command[0] != "cargo-berth":
                        return original(command, **options)
                    self.assertEqual(options["cwd"], self.first)
                    if command[1] == "board":
                        self.assertEqual(command, ["cargo-berth", "board", "--reservation", "stale", "--json"])
                        return subprocess.CompletedProcess(command, 0, json.dumps({"payload": {"data": board}}), "")
                    self.assertEqual(command, ["cargo-berth", "release", "stale", "--json"])
                    self.assertEqual(status, "active")
                    board["lifecycle"] = {"status": "released_after_checkpoint", "protected_tip": head,
                                          "disposition": "integrated"}
                    return subprocess.CompletedProcess(command, 0, json.dumps({"status": "integrated"}), "")

                with (mock.patch.object(subprocess, "run", side_effect=run),
                      contextlib.redirect_stdout(io.StringIO())):
                    with self.assertRaises(phase_reservation.StateRefused) as refused:
                        _ = phase_reservation.read_phase_work_name(directory, DIRECTOR_SESSION)
                    self.assertIn(f"Phase 2 cannot read its checkout because {missing} is missing.", str(refused.exception))
                    commands = [match[1] for match in re.finditer(r"`([^`]+)`", str(refused.exception))]
                    if status == "active":
                        with self.assertRaisesRegex(phase_reservation.StateRefused, "Release proof is missing") as clear:
                            _ = phase_reservation.clear(directory, repo=self.first)
                        self.assertEqual([match[1] for match in re.finditer(r"`([^`]+)`", str(clear.exception))], commands)
                        self.assertNotIn("--retire-orphan", str(refused.exception))
                        self.assertIn("If Berth reports integrated, run", str(refused.exception))
                        self.assertIn("If Berth refuses the release, keep the phase record.", str(refused.exception))
                        self.assertIn("Report reservation stale and the refusal to your producer.", str(refused.exception))
                    verbs: list[str] = []
                    for command in commands:
                        argv = shlex.split(command)
                        if argv[0] == "cd":
                            self.assertEqual(argv[:3], ["cd", str(self.first), "&&"])
                            self.assertEqual(subprocess.run(argv[3:], cwd=Path(argv[1]), check=False).returncode, 0)
                            verbs.append(argv[4])
                        else:
                            self.assertEqual(phase_reservation.main(argv[2:]), 0)
                            verbs.append(argv[2])
                    self.assertEqual(verbs, ["clear"] if status == "released_without_checkpoint"
                                     else ["release", "clear"])
                    self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_gone_unit_home_uses_the_surviving_main_checkout_for_the_query(self) -> None:
        directory, _ = self.gone_checkout_phase()
        (directory / phase_reservation.WORKTREE_FILE).unlink()
        shutil.rmtree(self.first)
        record = worktree_records.record_file(self.first)
        for have_record in (True, False):
            with self.subTest(have_record=have_record):
                if not have_record:
                    record.unlink()
                with (mock.patch.object(phase_reservation, "_reservation_board_data", return_value={}) as board,
                      self.assertRaises(phase_reservation.StateRefused) as refused):
                    phase_reservation.reset_for_start(directory, "2")
                board.assert_called_once_with(self.main, "stale")
                self.assertIn(f"because {self.first} is missing", str(refused.exception))
                query = shlex.split(str(refused.exception).split("`")[1])
                self.assertEqual(query, ["cd", str(self.main), "&&", "cargo-berth", "board",
                                         "--reservation", "stale", "--json"])
                self.assertTrue(Path(query[1]).is_dir())

    def test_gone_checkout_board_query_names_the_follow_up_commands(self) -> None:
        directory, _ = self.gone_checkout_phase()
        with (mock.patch.object(phase_reservation, "_reservation_board_data", return_value={}),
              self.assertRaises(phase_reservation.StateRefused) as refused):
            phase_reservation.reset_for_start(directory, "2")
        message = str(refused.exception)
        query, released, release, active = [shlex.split(command) for command in message.split("`")[1::2]]
        self.assertEqual(query[3:], ["cargo-berth", "board", "--reservation", "stale", "--json"])
        self.assertEqual(released, active)
        self.assertEqual(released[2], "clear")
        self.assertEqual(release, ["cd", str(self.first), "&&", "cargo-berth", "release", "stale", "--json"])
        self.assertNotIn("--retire-orphan", message)
        self.assertIn("For active, follow these steps. Run", message)
        self.assertIn("Report reservation stale and the refusal to your producer.", message)

    def test_gone_checkout_keeps_an_outstanding_reservation_even_with_a_tip(self) -> None:
        directory, _ = self.gone_checkout_phase()
        board = {"reservation_id": "stale", "lifecycle": {"status": "outstanding",
                 "protected_tip": phase_reservation.commit_id(self.first, "HEAD")}}
        with (mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board),
              self.assertRaisesRegex(phase_reservation.StateRefused, "outstanding") as refused):
            _ = phase_reservation.clear(directory)
        self.assertNotIn("--released", str(refused.exception))
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def test_gone_checkout_refusal_keeps_its_path_when_staff_is_unreadable(self) -> None:
        directory, missing = self.gone_checkout_phase()
        with (mock.patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("staff read failed")),
              self.assertRaisesRegex(phase_reservation.StateRefused, rf"Phase 2.*{re.escape(str(missing))}.*staff read failed")):
            phase_reservation.reset_for_start(directory, "2")

    def test_handoff_reports_a_closed_phase_with_a_missing_checkout(self) -> None:
        directory, _ = self.gone_checkout_phase()
        owner, = (row for row in staff.snapshot().rows if row.name == "reservation" and row.kind == "unit")
        owner = replace(owner, kind="test_unit", run=staff.OpenRun(self.session))
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({"open_phases": []}))
        head = phase_reservation.commit_id(self.first, "HEAD")
        board = {"reservation_id": "stale", "lifecycle": {"status": "active"}}
        for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            with (self.subTest(kind=kind), contextlib.redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board)):
                if kind == phase_reservation.PENDING:
                    phase_reservation.committed(directory, head)
                handoff = phase_reservation.capture_phase_handoff(owner)
                assert handoff is not None
                self.assertEqual(handoff["phases"], {})
                line, = errors.getvalue().splitlines()
                self.assertIn("Phase handoff skipped: Phase 2", line)
                if kind == phase_reservation.ACTIVE:
                    self.assertIn("cargo-berth release stale --json", line)
                    self.assertNotIn("--retire-orphan", line)
                else:
                    self.assertIn(f"--released {head}", line)

    def test_start_with_a_released_active_record_names_the_committed_command(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        checkpoint = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", checkpoint)))
        board = {"reservation_id": "r1", "lifecycle": {"status": "released_after_checkpoint", "protected_tip": checkpoint}}
        with (mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board),
              self.assertRaises(phase_reservation.StateRefused) as refused):
            phase_reservation.reset_for_start(directory, "1")
        command = ["committed", "--session-dir", str(self.session), "--phase", "1", "--repo", str(self.first),
                   "--commit", checkpoint]
        self.assertIn("Phase 1 still records Active. Berth reports released_after_checkpoint for reservation r1.",
                      str(refused.exception))
        self.assertIn(shlex.join(["python3", phase_reservation.__file__, *command]), str(refused.exception))
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main(command), 0)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.PENDING)

    def test_clear_matches_the_closed_phase_checkpoint_to_the_merge_tip(self) -> None:
        self.check_closed_phase_release(self.first)

    def test_clear_confirms_a_released_phase_after_its_checkout_disappears(self) -> None:
        self.check_closed_phase_release(self.second / "gone")

    def test_clear_confirms_a_released_ad_hoc_reservation_without_phase_history(self) -> None:
        phase = phase_reservation.EDIT_WORK_PREFIX + "d87d4f7a"
        reservation = "01a28542-bef7-7eb1-89e6-f1edf1b7c62d"
        directory = phase_reservation.phase_directory(self.session, phase)
        _ = phase_reservation.enroll(directory, phase, "board_ready")
        head = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition(reservation, "run-1", head)))
        commits: list[str] = []
        for message in ("checkpoint", "later"):
            _ = subprocess.run(["git", "-C", str(self.first), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "commit", "-q", "--allow-empty", "-m", message], check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)
            commits.append(phase_reservation.commit_id(self.first, "HEAD"))
        checkpoint, later = commits
        state_file = directory / phase_reservation.STATE_FILE
        marker = directory / phase_reservation.RELEASED_FILE
        active = {"reservation_id": reservation, "lifecycle": {"status": "active"}}
        released = {"reservation_id": reservation, "lifecycle": {"status": "released_after_checkpoint",
                    "protected_tip": checkpoint, "disposition": "integrated"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=active):
            with self.assertRaisesRegex(phase_reservation.StateRefused, "Release proof is missing"):
                _ = phase_reservation.clear(directory, checkpoint, self.first)
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=released):
            with self.assertRaisesRegex(phase_reservation.StateRefused, f"pass --released {checkpoint}"):
                _ = phase_reservation.clear(directory, repo=self.first)
            with self.assertRaisesRegex(phase_reservation.StateRefused, "does not contain"):
                _ = phase_reservation.clear(directory, later, self.first)
            self.assertTrue(state_file.exists())
            self.assertFalse(marker.exists())
            self.assertTrue(phase_reservation.clear(directory, checkpoint[:11], self.first))
        self.assertFalse(directory.exists())
        self.assertEqual(list((self.session / "tmp").iterdir()), [])

    def test_a_claim_that_waits_for_the_release_of_an_edit_gets_a_new_folder(self) -> None:
        directory = phase_reservation.phase_directory(self.session, phase_reservation.EDIT_WORK_PREFIX + "d87d4f7a")
        _ = phase_reservation.enroll(directory, directory.name, "board_ready")
        waits, acquire = Event(), worker_lifecycle.acquire_flock

        def acquire_after_notice(lock: int | worker_lifecycle.LockFileDescriptor) -> None:
            if current_thread() is claim:
                waits.set()
            acquire(lock)

        def enroll_again() -> None:
            _ = phase_reservation.enroll(directory, directory.name, "unconfigured")

        claim = Thread(target=enroll_again)
        with mock.patch.object(worker_lifecycle, "acquire_flock", acquire_after_notice):
            with phase_reservation.phase_lock(directory):
                claim.start()
                self.assertTrue(waits.wait(TEST_HANG_GUARD_SECS))
                phase_reservation._remove_released_edit(directory)  # pyright: ignore[reportPrivateUsage]
            claim.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(claim.is_alive())
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.NOT_ENROLLED)
        self.assertTrue((directory / (phase_reservation.BASELINE_FILE + ".lock")).is_file())

    def test_clear_accepts_a_berth_release_that_proves_rewritten_integration_without_phase_history(self) -> None:
        # widget phase 37: Berth proved the work integrated as a rewritten commit while the phase stayed open.
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.session / "history")})))
        reservation = "01a290d9-c909-7dc2-9d4d-ba8a9a8dc727"
        directory = phase_reservation.phase_directory(self.session, "37")
        _ = phase_reservation.enroll(directory, "37", "board_ready")
        checkpoint = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition(reservation, "run-1", checkpoint)))

        def board(disposition: dict[str, str]) -> dict[str, object]:
            return {"reservation_id": reservation, "lifecycle": {"status": "released_after_checkpoint",
                    "protected_tip": checkpoint, "disposition": disposition}}

        kept = board({"kind": "kept_on_branch", "evidence": "The phase stopped."})
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=kept):
            with self.assertRaisesRegex(phase_reservation.StateRefused, "No phase history proves closure"):
                _ = phase_reservation.clear(directory, repo=self.first)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        rewritten = board({"kind": "rewritten_integration", "evidence": "af10008bd7fc5517831851d81f0c1cb7bd354a90"})
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=rewritten):
            self.assertTrue(phase_reservation.clear(directory, repo=self.first))
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), checkpoint)

    def closed_phase_history(self, phase: str, checkpoint: str | None) -> Path:
        history = self.session / "history"
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(history)})))
        events_path = plan_history.run_events_path(self.session)
        events_path.parent.mkdir(parents=True)
        fields = {"phase_id": phase, "phase_instance_id": "work-1"}
        events = [{"event_type": "run_started"}, {"event_type": "phase_started", **fields}]
        if checkpoint is not None:
            events.append({"event_type": "checkpoint", "checkpoint_commit": checkpoint, **fields})
        events.append({"event_type": "phase_finished", "status": "completed", **fields})
        _ = events_path.write_text("".join(json.dumps(event) + "\n" for event in events))
        return history

    def finished_phase_without_checkpoint(self) -> tuple[staff.StaffRow, Path, Path]:
        directory, checkout = self.gone_checkout_phase()
        owner = next(row for row in staff.snapshot().rows if row.kind == "unit")
        owner = replace(owner, run=staff.OpenRun(self.session))
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({"open_phases": []}))
        _ = self.closed_phase_history("2", None)
        return owner, directory, checkout

    def test_removal_without_cargo_berth_requires_an_absent_ledger(self) -> None:
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        owner = next(row for row in staff.snapshot().rows if row.kind == "unit")
        snapshot = staff.StaffSnapshot((replace(owner, run=staff.OpenRun(self.session)),))
        with mock.patch.dict(os.environ, {"PATH": str(self.case / "no-tools")}):
            with self.subTest(ledger="absent"), mock.patch.object(phase_reservation, "release_checkout") as release:
                self.assertEqual(phase_reservation.release_before_removal(self.first, self.main, snapshot), [])
                release.assert_called_once()
            ledger.mkdir()
            with self.subTest(ledger="present"), self.assertRaisesRegex(phase_reservation.StateRefused, "board unavailable.*cargo-berth"):
                _ = phase_reservation.release_before_removal(self.first, self.main, snapshot)

    def test_discard_keeps_a_claim_when_the_ledger_is_busy(self) -> None:
        path = busy_checkout_ledger(self.case, self.second, dict(os.environ))
        command = self.case / "berth-bin/cargo-berth"
        original = command.read_text()
        for status in ("ledger_busy", "target_uncovered", "checkpointed_pending_paths_unavailable"):
            reason = "fixture ledger busy" if status == "ledger_busy" else status
            if status != "ledger_busy":
                data = {"reservation_id": "fixture-claim", "status": status, "target": "refs/heads/main"}
                answer = {"verb": "release", "status": "outstanding", "reservations": ["fixture-claim"],
                          "message": reason, "payload": {"kind": "release", "data": data}}
                _ = command.write_text(original.partition("fi\n")[0] + "fi\n"
                                       + 'if [ "$2" = --abandon ]; then echo "unexpected abandonment"; exit 1; fi\n'
                                       + f"echo {shlex.quote(json.dumps(answer))}\n")
            with self.subTest(status=status), mock.patch.dict(os.environ, {"PATH": path}), self.assertRaisesRegex(
                    phase_reservation.StateRefused, f"fixture-claim: {reason}"):
                _ = phase_reservation.release_before_removal(self.second, self.main, staff.snapshot(), discard=self.drop())

    def berth_answers(self, *answers: tuple[int, dict[str, object]]) -> Path:
        """Put a cargo-berth stand-in on PATH. Each release takes the next answer and logs its arguments."""
        folder = Path(tempfile.mkdtemp(dir=self.case))
        for number, (code, answer) in enumerate(answers):
            _ = (folder / f"answer-{number}").write_text(f"echo {shlex.quote(json.dumps(answer))}\nexit {code}\n")
        calls = folder / "calls"
        calls.touch()
        command = folder / "cargo-berth"
        _ = command.write_text(f"""#!/bin/sh
if [ "$1" = board ]; then
    echo {shlex.quote(json.dumps(checkout_board(self.second)))}
    exit 0
fi
answer={shlex.quote(str(folder))}/answer-$(($(wc -l < {shlex.quote(str(calls))})))
echo "$*" >> {shlex.quote(str(calls))}
. "$answer"
""")
        command.chmod(0o755)
        path = str(folder) + os.pathsep + os.environ["PATH"]
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object], mock.patch.dict(os.environ, {"PATH": path})))
        return calls

    @staticmethod
    def release_answer(status: str, data: dict[str, object], *, version: int, state: str = "") -> dict[str, object]:
        payload: dict[str, object] = {"kind": "release", "data": {"reservation_id": "fixture-claim", **data}}
        if state:
            payload["reservation_state"] = state
        return {"output_contract_version": version, "verb": "release", "status": status,
                "reservations": ["fixture-claim"], "message": "fixture reason", "payload": payload}

    def test_discard_abandons_an_open_claim_in_both_berth_contracts(self) -> None:
        self.protect(phase_reservation.commit_id(self.second, "HEAD"))
        pending: dict[str, object] = {"status": "checkpointed", "pending_paths": ["code.txt"]}
        abandoned: dict[str, object] = {"status": "released", "disposition": {"kind": "abandoned"}}
        for version, code, opened, ended in ((6, 0, "", ""), (7, 8, "open", "ended_now")):
            with self.subTest(version=version):
                calls = self.berth_answers((code, self.release_answer("outstanding", pending, version=version, state=opened)),
                                           (0, self.release_answer("released", abandoned, version=version, state=ended)))
                self.assertEqual(phase_reservation.release_before_removal(
                    self.second, self.main, staff.snapshot(), discard=self.drop()), ["fixture-claim"])
                self.assertEqual(calls.read_text().splitlines(), [
                    "release fixture-claim --json", "release --abandon --why drop fixture-claim --json"])

    def judged_answer(self, evidence: str = "not_integrated", *, code: int = 8, envelope: str = "outstanding", state: str = "open",
                      paths: list[str] | None = None) -> tuple[int, dict[str, object]]:
        """The answer of a second release. A later cargo-berth also names the pending paths."""
        data: dict[str, object] = {"status": "evidence_revalidated", "evidence": {"status": evidence},
                                   "marker": {"status": "already_absent"}}
        if paths is not None:
            data["pending_paths"] = paths
        return code, self.release_answer(envelope, data, version=7, state=state)

    def drop(self) -> phase_reservation.Discard:
        def save_commit(commit: str) -> str:
            worktrees.save_discard_tips(self.main, "topic", (commit,), "")
            return worktrees.restore_line("topic", commit)

        return phase_reservation.Discard("drop", save_commit)

    def saved_answer(self, status: str, paths: tuple[str, ...] | None = ()) -> tuple[int, dict[str, object]]:
        """The answer of a release that saved the commit. Without paths, cargo-berth could not list them."""
        data: dict[str, object] = {"status": status}
        if paths is not None:
            data["pending_paths"] = list(paths)
        return 8, self.release_answer("outstanding", data, version=7, state="open")

    def abandoned_answer(self) -> tuple[int, dict[str, object]]:
        return 0, self.release_answer("released", {"status": "released", "disposition": {"kind": "abandoned"}},
                                      version=7, state="ended_now")

    def protect(self, commit: str) -> None:
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object], mock.patch.object(
            phase_reservation, "_lifecycle", return_value={"status": "outstanding", "protected_tip": commit})))

    def test_discard_abandons_a_claim_that_berth_judged_not_integrated(self) -> None:
        self.protect(phase_reservation.commit_id(self.second, "HEAD"))
        ended = self.abandoned_answer()
        plain, abandon = "release fixture-claim --json", "release --abandon --why drop fixture-claim --json"
        for name, answers, expected in (
                ("judged", (self.judged_answer(), ended), [plain, abandon]),
                ("judged with paths", (self.judged_answer(paths=["other.rs"]), ended), [plain, abandon]),
                *((status, (self.saved_answer(status, None), self.judged_answer(), ended), [plain, plain, abandon]) for status in (
                    "checkpointed_pending_paths_unavailable", "resnapshotted_pending_paths_unavailable")),
                ("saved, then judged", (self.saved_answer("checkpointed"), self.judged_answer(), ended), [plain, plain, abandon]),
                ("saved again, then judged", (self.saved_answer("resnapshotted"), self.judged_answer(), ended),
                 [plain, plain, abandon])):
            with self.subTest(name):
                calls = self.berth_answers(*answers)
                self.assertTrue(phase_reservation._release_holder(  # pyright: ignore[reportPrivateUsage]
                    self.second, "fixture-claim", self.drop()))
                self.assertEqual(calls.read_text().splitlines(), expected)

    def test_a_judged_claim_stays_without_a_discard_or_without_a_not_integrated_judgment(self) -> None:
        self.protect(phase_reservation.commit_id(self.second, "HEAD"))
        other = self.judged_answer()
        cast(dict[str, object], cast(dict[str, object], other[1]["payload"])["data"])["reservation_id"] = "other-claim"
        for name, discard, answer in (
                ("no discard", "", self.judged_answer()),
                ("unknown object", "drop", self.judged_answer("object_unknown", code=9, envelope="object_unknown")),
                ("rewritten target", "drop", self.judged_answer("trunk_rewritten", envelope="trunk_rewritten")),
                ("evidence differs", "drop", self.judged_answer("object_unknown")),
                ("ended", "drop", self.judged_answer(code=2, state="already_ended")),
                ("other reservation", "drop", other)):
            with self.subTest(name):
                calls = self.berth_answers(answer)
                with self.assertRaisesRegex(phase_reservation.StateRefused, "fixture-claim: fixture reason"):
                    _ = phase_reservation.release_before_removal(self.second, self.main, staff.snapshot(), discard=self.drop() if discard else None)
                self.assertEqual(calls.read_text(), "release fixture-claim --json\n")

    def test_discard_stops_after_two_answers_that_only_saved_the_commit(self) -> None:
        self.protect(phase_reservation.commit_id(self.second, "HEAD"))
        calls = self.berth_answers(self.saved_answer("checkpointed"), self.saved_answer("resnapshotted"), self.abandoned_answer())
        with self.assertRaisesRegex(phase_reservation.StateRefused, "fixture-claim: fixture reason"):
            _ = phase_reservation.release_before_removal(self.second, self.main, staff.snapshot(), discard=self.drop())
        self.assertEqual(calls.read_text(), "release fixture-claim --json\n" * 2)

    def lost_commit(self, name: str) -> tuple[str, str]:
        """Protect a commit that the branch then loses. Return the commit and the name of its hidden ref."""
        def git(*arguments: str) -> str:
            return subprocess.run(["git", "-C", str(self.second), *arguments], check=True, capture_output=True, text=True,
                                  timeout=TEST_HANG_GUARD_SECS).stdout.strip()

        _ = git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty", "-m", name)
        lost = git("rev-parse", "HEAD")
        _ = git("reset", "-q", "--hard", "HEAD~1")
        self.protect(lost)
        return lost, worktrees.discarded_ref("topic", lost)

    def test_discard_saves_a_protected_commit_that_the_branch_lost(self) -> None:
        for name, answer in (("pending", self.saved_answer("outstanding", ("code.txt",))), ("judged", self.judged_answer())):
            with self.subTest(name):
                lost, ref = self.lost_commit(name)
                calls = self.berth_answers(answer, self.abandoned_answer())
                abandonment = calls.with_name("answer-1")
                # The abandonment fails if the hidden ref does not have the commit yet.
                _ = abandonment.write_text(f'[ "$(git rev-parse {shlex.quote(ref)})" = {lost} ] || exit 1\n' + abandonment.read_text())
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(phase_reservation.release_before_removal(
                        self.second, self.main, staff.snapshot(), discard=self.drop()), ["fixture-claim"])
                self.assertEqual(calls.read_text().splitlines(), [
                    "release fixture-claim --json", "release --abandon --why drop fixture-claim --json"])
                self.assertEqual(phase_reservation.commit_id(self.main, ref), lost)
                self.assertIn(f"Saved protected commit {lost} of reservation fixture-claim", output.getvalue())
                self.assertIn(f"{ref}: git push origin {lost}:refs/heads/topic\n", output.getvalue())

    def test_discard_keeps_a_claim_when_its_protected_commit_cannot_be_saved(self) -> None:
        for name, answer in (("pending", self.saved_answer("outstanding", ("code.txt",))), ("judged", self.judged_answer())):
            for cause, reason in (("absent object", "cannot save protected commit {}: the repository lacks commit"),
                                  ("ref in use", "cannot save protected commit {}: refs/rescue/discarded/topic/"),
                                  ("no commit", "the board names no protected commit to save")):
                with self.subTest(name, cause=cause):
                    commit = "2" * 40 if cause == "absent object" else ""
                    if cause == "ref in use":
                        commit, ref = self.lost_commit(f"{name} {cause}")
                        _ = subprocess.run(["git", "-C", str(self.main), "update-ref", ref, "HEAD"], check=True,
                                           timeout=TEST_HANG_GUARD_SECS)
                    else:
                        self.protect(commit)
                    calls = self.berth_answers(answer, self.abandoned_answer())
                    with self.assertRaisesRegex(phase_reservation.StateRefused, reason.format(commit)):
                        _ = phase_reservation.release_before_removal(
                            self.second, self.main, staff.snapshot(), discard=self.drop())
                    self.assertEqual(calls.read_text(), "release fixture-claim --json\n")

    def test_a_claim_abandoned_before_counts_as_abandoned_for_each_evidence_status(self) -> None:
        for status in ("outstanding", "integrated", "object_unknown", "released"):
            for kind, abandoned in (("abandoned", True), ("kept_on_branch", False)):
                with self.subTest(status=status, kind=kind):
                    settled: dict[str, object] = {"status": "already_settled", "disposition": {"kind": kind}}
                    _ = self.berth_answers((0, self.release_answer(status, settled, version=7, state="already_ended")))
                    release = phase_reservation._release_holder  # pyright: ignore[reportPrivateUsage]
                    self.assertIs(release(self.second, "fixture-claim", self.drop()), abandoned)

    def test_discard_keeps_each_claim_that_berth_did_not_report_open_with_pending_paths(self) -> None:
        pending: dict[str, object] = {"status": "checkpointed", "pending_paths": ["code.txt"]}
        rewritten: dict[str, object] = {"status": "evidence_revalidated"}
        for code, status, data, state in ((9, "outstanding", pending, "open"), (4, "outstanding", pending, "unknown"),
                                          (6, "outstanding", pending, "unknown"), (0, "outstanding", pending, "open"),
                                          (8, "outstanding", pending, ""), (8, "trunk_rewritten", rewritten, "open")):
            with self.subTest(code=code, status=status, state=state):
                calls = self.berth_answers((code, self.release_answer(status, data, version=7, state=state)))
                with self.assertRaisesRegex(phase_reservation.StateRefused, "fixture-claim: fixture reason"):
                    _ = phase_reservation.release_before_removal(self.second, self.main, staff.snapshot(), discard=self.drop())
                self.assertEqual(calls.read_text(), "release fixture-claim --json\n")

    def test_release_claim_confirms_only_an_ended_reservation_in_both_berth_contracts(self) -> None:
        for version, code, status, state, expected in (
                (6, 0, "integrated", "", "integrated"), (6, 0, "released", "", "released"), (6, 0, "outstanding", "", ""),
                (7, 0, "integrated", "already_ended", "integrated"), (7, 0, "object_unknown", "already_ended", "released"),
                (7, 0, "released", "ended_now", "released"), (7, 8, "outstanding", "open", ""),
                (7, 9, "object_unknown", "open", ""), (7, 0, "released", "open", ""), (7, 2, "trunk_rewritten", "already_ended", "")):
            with self.subTest(version=version, code=code, status=status, state=state):
                _ = self.berth_answers((code, self.release_answer(status, {}, version=version, state=state)))
                refused = (contextlib.nullcontext() if expected
                           else self.assertRaisesRegex(phase_reservation.StateRefused, "fixture reason"))
                with refused:
                    self.assertEqual(phase_reservation.release_claim(self.second, "fixture-claim", "", keep_work=False), expected)

    def test_checkout_removal_accepts_berth_release_after_an_unrecorded_checkpoint(self) -> None:
        owner, directory, checkout = self.finished_phase_without_checkpoint()
        checkout.mkdir()
        board = {"reservation_id": "stale", "lifecycle": {"status": "released_after_checkpoint"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board):
            phase_reservation.release_checkout(owner, checkout, self.main)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def test_checkout_removal_clears_another_missing_checkout(self) -> None:
        owner, directory, missing = self.finished_phase_without_checkpoint()
        self.assertFalse(missing.exists())
        board = {"reservation_id": "stale", "lifecycle": {"status": "released_after_checkpoint"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board):
            phase_reservation.release_checkout(owner, self.first, self.main)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_checkout_removal_releases_an_open_phase_on_main(self) -> None:
        self.check_open_checkout("main", release=True)

    def test_checkout_removal_ignores_another_projects_receipt_for_an_open_phase(self) -> None:
        self.check_open_checkout("receipt", release=False)

    def test_checkout_removal_keeps_an_open_phase_with_a_checkpoint(self) -> None:
        self.check_open_checkout("unmerged", release=False)

    def test_checkout_removal_keeps_an_open_phase_without_a_main_ref(self) -> None:
        self.check_open_checkout("missing", release=False)

    def check_open_checkout(self, proof: str, *, release: bool) -> None:
        def git(*args: str) -> None:
            _ = subprocess.run(["git", "-C", str(self.second), *args], check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)

        if proof in ("main", "unmerged"):
            git("update-ref", "refs/remotes/origin/main", "HEAD")
        else:
            git("update-ref", "-d", "refs/remotes/origin/main")
        if proof == "unmerged":
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-q", "--allow-empty", "-m", "phase work")
        _ = self.phases({"1": self.first, "2": self.second})
        owner = next(row for row in staff.snapshot().rows if row.kind == "unit")
        owner = replace(owner, run=staff.OpenRun(self.session))
        directory = phase_reservation.phase_directory(self.session, "2")
        _ = phase_reservation.enroll(directory, "2", "board_ready")
        pair = ("01a25692-9bbe-7182-b112-729e2bd6d7a8", "01a25691-775a-7f52-aee9-e8e97224c0e0")
        head = phase_reservation.commit_id(self.second, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition(*pair, head)))
        original = phase_reservation.read_state(directory)
        fields = {"phase_id": "2", "phase_instance_id": "2"}
        events = [{"event_type": "run_started"}, {"event_type": "phase_started", **fields},
                  {"event_type": "checkpoint", "checkpoint_commit": head, **fields}]
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.session / "history")}):
            path = plan_history.run_events_path(self.session)
            path.parent.mkdir(parents=True)
            _ = path.write_text("".join(json.dumps(event) + "\n" for event in events))
            if proof == "receipt":
                receipt = {"project": "other", "target_branch": "main",
                           "event_type": "merge_receipt", "phase_id": "2", "source_checkpoint": head, "merge_commit": head}
                _ = (plan_history.history_root() / "merge_receipts.jsonl").write_text(json.dumps(receipt) + "\n")
            released = {"status": "released_after_checkpoint", "protected_tip": head}
            with (mock.patch.object(phase_reservation, "_lifecycle", side_effect=[{"status": "active"}, released]),
                  mock.patch.object(phase_reservation, "session_reservation", return_value=pair),
                  mock.patch.object(phase_reservation, "_berth") as berth):
                phase_reservation.release_checkout(owner, self.second, self.main)
                if release:
                    berth.assert_called_once()
                    self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
                    self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), head)
                    return
                self.assertNotIn("release", [call.args[1] for call in berth.call_args_list])
        self.assertEqual(phase_reservation.read_state(directory), original)
        self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def test_checkout_removal_keeps_an_open_phase_when_its_own_checkout_goes(self) -> None:
        directory, checkout = self.gone_checkout_phase()
        checkout.mkdir()
        owner = next(row for row in staff.snapshot().rows if row.kind == "unit")
        owner = replace(owner, run=staff.OpenRun(self.session))
        board = {"reservation_id": "stale", "lifecycle": {"status": "released_after_checkpoint"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board):
            phase_reservation.release_checkout(owner, checkout, self.main)
        checkout.rmdir()
        self.assertEqual(phase_reservation.read_state(directory).get("kind"), phase_reservation.ACTIVE)

    def test_checkout_removal_keeps_an_open_phase_with_a_missing_checkout(self) -> None:
        directory, missing = self.gone_checkout_phase()
        self.assertFalse(missing.exists())
        owner = next(row for row in staff.snapshot().rows if row.kind == "unit")
        owner = replace(owner, run=staff.OpenRun(self.session))
        _ = self.closed_phase_history("2", None)
        board = {"reservation_id": "stale", "lifecycle": {"status": "released_after_checkpoint"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board):
            phase_reservation.release_checkout(owner, self.first, self.main)
        self.assertEqual(phase_reservation.read_state(directory).get("kind"), phase_reservation.ACTIVE)

    def test_checkout_removal_checks_the_receipt_for_another_missing_checkout(self) -> None:
        directory, missing = self.gone_checkout_phase()
        self.assertFalse(missing.exists())
        owner = next(row for row in staff.snapshot().rows if row.kind == "unit")
        owner = replace(owner, run=staff.OpenRun(self.session))
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({"open_phases": []}))
        head = phase_reservation.commit_id(self.first, "HEAD")
        history = self.closed_phase_history("2", head)
        target = phase_reservation.phase_directory(self.session, "3")
        target.mkdir()
        _ = (target / phase_reservation.WORKTREE_FILE).write_text(str(self.first) + "\n")
        _ = phase_reservation.enroll(target, "3", "board_ready")
        self.assertTrue(phase_reservation.record_active(target, phase_reservation.Acquisition("target", "run", head)))
        fields = {"phase_id": "3", "phase_instance_id": "work-2"}
        with plan_history.run_events_path(self.session).open("a") as events:
            _ = events.write(json.dumps({"event_type": "phase_started", **fields}) + "\n")
            _ = events.write(json.dumps({"event_type": "phase_finished", "status": "completed", **fields}) + "\n")

        def board(root: Path, reservation_id: str) -> dict[str, object]:
            self.assertEqual(root, self.main)
            return {"reservation_id": reservation_id,
                    "lifecycle": {"status": "released_after_checkpoint", "protected_tip": head}}

        original = phase_reservation.read_state(directory)
        with mock.patch.object(phase_reservation, "_reservation_board_data", side_effect=board):
            phase_reservation.release_checkout(owner, self.first, self.main)
            self.assertEqual(phase_reservation.read_state(directory), original)
            self.assertFalse((target / phase_reservation.STATE_FILE).exists())
            receipt = {"event_type": "merge_receipt", "phase_id": "2", "source_checkpoint": head, "merge_commit": head}
            _ = (history / "merge_receipts.jsonl").write_text(json.dumps(receipt) + "\n")
            phase_reservation.release_checkout(owner, self.first, self.main)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), head)

    def test_checkout_removal_keeps_a_new_enrollment(self) -> None:
        owner, directory, checkout = self.finished_phase_without_checkpoint()
        checkout.mkdir()
        lock = phase_reservation.phase_lock

        def restart(path: Path) -> contextlib.AbstractContextManager[None]:
            with mock.patch.object(phase_reservation, "phase_lock", lock):
                self.assertTrue(phase_reservation.clear(path, repo=self.main))
                _ = phase_reservation.enroll(path, "2", "board_ready")
            return lock(path)

        board = {"reservation_id": "stale", "lifecycle": {"status": "released_without_checkpoint"}}
        with (mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board),
              mock.patch.object(phase_reservation, "phase_lock", side_effect=restart) as acquire):
            phase_reservation.release_checkout(owner, checkout, self.main)
        acquire.assert_called_once_with(directory)
        self.assertEqual(phase_reservation.read_state(directory).get("kind"), phase_reservation.AWAITING_FIRST_TOUCH)

    def test_checkout_removal_clears_a_release_without_a_checkpoint(self) -> None:
        owner, directory, checkout = self.finished_phase_without_checkpoint()
        checkout.mkdir()
        for status in ("active", "outstanding", ""):
            held = {"reservation_id": "stale", "lifecycle": {"status": status}}
            with self.subTest(status=status), mock.patch.object(phase_reservation, "_reservation_board_data", return_value=held):
                phase_reservation.release_checkout(owner, checkout, self.main)
                self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        board = {"reservation_id": "stale", "lifecycle": {"status": "released_without_checkpoint"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board):
            phase_reservation.release_checkout(owner, checkout, self.main)
        checkout.rmdir()
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def check_closed_phase_release(self, checkout: Path) -> None:
        phase = "berth-2562"
        reservation = "01a25692-9bbe-7182-b112-729e2bd6d7a8"
        run_id = "01a25691-775a-7f52-aee9-e8e97224c0e0"
        directory = phase_reservation.phase_directory(self.session, phase)
        _ = phase_reservation.enroll(directory, phase, "board_ready")
        head = phase_reservation.commit_id(self.first, "HEAD")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition(reservation, run_id, head)))
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(checkout))
        commits: list[str] = []
        for message in ("checkpoint", "merge"):
            _ = subprocess.run(["git", "-C", str(self.first), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "commit", "-q", "--allow-empty", "-m", message], check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)
            commits.append(phase_reservation.commit_id(self.first, "HEAD"))
        checkpoint, merged = commits
        history = self.closed_phase_history(phase, checkpoint)
        board = {"reservation_id": reservation, "lifecycle": {"status": "released_after_checkpoint",
                 "protected_tip": merged, "disposition": "integrated"}}
        state_file = directory / phase_reservation.STATE_FILE
        marker = directory / phase_reservation.RELEASED_FILE
        receipt = {"event_type": "merge_receipt", "phase_id": phase, "source_checkpoint": checkpoint,
                   "merge_commit": merged}
        receipts = history / "merge_receipts.jsonl"
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=board) as query:
            with self.assertRaisesRegex(phase_reservation.StateRefused, "No merge receipt"):
                _ = phase_reservation.clear(directory, repo=checkout)
            _ = receipts.write_text(json.dumps({**receipt, "merge_commit": head}) + "\n")
            with self.assertRaisesRegex(phase_reservation.StateRefused, "No merge receipt"):
                _ = phase_reservation.clear(directory, repo=checkout)
            self.assertTrue(state_file.exists())
            self.assertFalse(marker.exists())

            _ = receipts.write_text(json.dumps(receipt) + "\n")
            self.assertTrue(phase_reservation.clear(directory, repo=checkout))
            self.assertFalse(state_file.exists())
            self.assertEqual(marker.read_text().strip(), checkpoint)
            query.assert_called_with(self.first, reservation)

    def recorded_checkpoint(self, checkout: Path, *, ticket: str = "") -> tuple[Path, str]:
        """Phase 2 waits for the release of its checkpoint, a commit of its branch that main does not have yet."""
        _ = self.phases({"1": self.first, "2": self.second})
        directory = phase_reservation.phase_directory(self.session, "2")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(checkout) + "\n")
        _ = self.git(self.second, "commit", "-q", "--allow-empty", "-m", "checkpoint")
        checkpoint = self.git(self.second, "rev-parse", "HEAD")
        _ = self.git(self.main, "update-ref", "refs/remotes/origin/main", "main")
        pending = {"reservation_id": "r2", "coordination_run_id": "c2", "phase": "2", "phase_start_head": checkpoint,
                   "checkpoint_commit": checkpoint}
        if ticket:
            pending |= {phase_reservation.HELD_FOR_TICKET: ticket, phase_reservation.WORKTREE: str(checkout)}
        phase_reservation._write_state(  # pyright: ignore[reportPrivateUsage]
            directory, {"kind": phase_reservation.PENDING, phase_reservation.PENDING_FIELD: pending})
        return directory, checkpoint

    def merge(self, commit: str) -> None:
        """Put the commit on main, on origin and in the checkout."""
        _ = self.git(self.main, "merge", "-q", "--ff-only", commit)
        _ = self.git(self.main, "update-ref", "refs/remotes/origin/main", commit)

    @contextlib.contextmanager
    def berth_reports(self, data: dict[str, object], *, target: str = "refs/heads/main",
                      repository: Path | None = None) -> Generator[None]:
        """Berth gives `data` for reservation r2; another repository than `repository` does not know it."""
        from scripts.lib import berth_board

        def answer(root: Path, reservation: str) -> dict[str, object]:
            if repository is not None and root != repository:
                return {"reservation_id": reservation, "status": "unknown_reservation"}
            return data

        entries = (berth_board.Reservation("r2", target, self.second, "fixture", (), "released", "clear"),) if target else ()
        with (mock.patch.object(phase_reservation, "_reservation_board_data", side_effect=answer),
              mock.patch.object(berth_board, "read_board", return_value=berth_board.Board(entries))):
            yield

    def check_record_stays(self, directory: Path, reason: str) -> None:
        before = phase_reservation.read_state(directory)
        with self.assertRaisesRegex(phase_reservation.StateRefused, reason):
            _ = phase_reservation.clear(directory, repo=self.main)
        self.assertEqual(phase_reservation.read_state(directory), before)
        self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def check_record_closes(self, directory: Path, checkpoint: str) -> None:
        self.assertTrue(phase_reservation.clear(directory, repo=self.main))
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), checkpoint)

    def test_clear_closes_a_retired_orphan_when_main_has_its_commit(self) -> None:
        # List 6219: Berth retired the claims of merged phases as orphans, and their records could not close.
        directory, checkpoint = self.recorded_checkpoint(self.second / "gone")
        with self.berth_reports(RETIRED_ORPHAN):
            self.check_record_stays(directory, f"{checkpoint} is not on refs/remotes/origin/main")
            self.merge(checkpoint)
            self.check_record_closes(directory, checkpoint)

    def test_clear_keeps_a_record_without_both_proofs(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second)
        self.merge(checkpoint)
        active: dict[str, object] = {"reservation_id": "r2", "lifecycle": {"status": "active"}}
        other: dict[str, object] = {**RETIRED_ORPHAN, "reservation_id": "r3"}
        for data, target, reason in ((active, "refs/heads/main", "reports active for reservation r2"),
                                     ({}, "refs/heads/main", "reports no lifecycle for reservation r2"),
                                     (other, "refs/heads/main", "for reservation r2"),
                                     (RETIRED_ORPHAN, "", "No source names the target branch"),
                                     (RETIRED_ORPHAN, "refs/heads/absent", "Git cannot compare .*origin/absent.*fatal")):
            with self.subTest(reason=reason), self.berth_reports(data, target=target):
                self.check_record_stays(directory, reason)

    def test_clear_reads_the_fetched_target_of_a_repository_with_a_remote(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second)
        _ = self.git(self.main, "merge", "-q", "--ff-only", checkpoint)
        with self.berth_reports(RETIRED_ORPHAN):
            self.check_record_stays(directory, "is not on refs/remotes/origin/main.*fetch origin")
            _ = self.git(self.main, "update-ref", "refs/remotes/origin/main", checkpoint)
            self.check_record_closes(directory, checkpoint)

    def test_clear_accepts_a_merge_branch_that_goes_to_the_default_branch_of_the_remote(self) -> None:
        # List 6219: Hana pushes its merge branch to origin/main, and origin/<merge branch> stays old.
        directory, checkpoint = self.recorded_checkpoint(self.second)
        for ref in ("refs/heads/next", "refs/remotes/origin/next"):
            _ = self.git(self.main, "update-ref", ref, "main")
        _ = self.git(self.main, "remote", "set-head", "origin", "--delete")
        with self.berth_reports(RETIRED_ORPHAN, target="refs/heads/next"):
            _ = self.git(self.main, "update-ref", "refs/heads/next", checkpoint)
            self.check_record_stays(directory, "does not set origin/HEAD")
            _ = self.git(self.main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            self.check_record_stays(directory, "is not on refs/remotes/origin/next or refs/remotes/origin/main")
            _ = self.git(self.main, "update-ref", "refs/heads/next", "main")
            _ = self.git(self.main, "update-ref", "refs/remotes/origin/main", checkpoint)
            self.check_record_stays(directory, "is not on refs/remotes/origin/next")
            _ = self.git(self.main, "update-ref", "refs/heads/next", checkpoint)
            self.check_record_closes(directory, checkpoint)

    def test_clear_reads_the_local_target_of_a_repository_without_a_remote(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second)
        _ = self.git(self.main, "remote", "remove", "origin")
        with self.berth_reports(RETIRED_ORPHAN):
            self.check_record_stays(directory, f"{checkpoint} is not on refs/heads/main")
            _ = self.git(self.main, "merge", "-q", "--ff-only", checkpoint)
            self.check_record_closes(directory, checkpoint)

    def test_clear_keeps_the_record_of_a_ticket_that_did_not_merge(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second, ticket="names-1")
        self.merge(checkpoint)
        with self.berth_reports(RETIRED_ORPHAN):
            self.check_record_stays(directory, "the pending release names checkpoint")

    def test_an_unknown_reservation_counts_only_in_the_repository_of_the_phase(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second)
        self.merge(checkpoint)
        unknown: dict[str, object] = {"reservation_id": "r2", "status": "unknown_reservation"}
        with self.berth_reports(unknown):
            with mock.patch.object(phase_reservation, "_phase_repository", return_value=None):
                self.check_record_stays(directory, "reports unknown_reservation for reservation r2")
            self.check_record_closes(directory, checkpoint)

    def test_clear_reads_an_active_record_in_the_repository_of_its_checkout(self) -> None:
        # List 6219: the record named a reservation of another repository than the one of the command.
        directory, checkpoint = self.recorded_checkpoint(self.second)
        phase_reservation._write_state(directory, {  # pyright: ignore[reportPrivateUsage]
            "kind": phase_reservation.ACTIVE, "active_phase_reservation": {
                "reservation_id": "r2", "coordination_run_id": "c2", "phase": "2", "phase_start_head": checkpoint}})
        integrated: dict[str, object] = {"reservation_id": "r2", "lifecycle": {
            "status": "released_after_checkpoint", "protected_tip": checkpoint, "disposition": {"kind": "integrated"}}}
        with self.berth_reports(integrated, repository=self.second):
            self.check_record_closes(directory, checkpoint)

    def test_clear_reads_the_commit_of_an_active_record_from_the_history(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second)
        phase_reservation._write_state(directory, {  # pyright: ignore[reportPrivateUsage]
            "kind": phase_reservation.ACTIVE, "active_phase_reservation": {
                "reservation_id": "r2", "coordination_run_id": "c2", "phase": "2", "phase_start_head": checkpoint}})
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({"open_phases": []}))
        _ = self.closed_phase_history("2", checkpoint)
        unknown: dict[str, object] = {"reservation_id": "r2", "status": "unknown_reservation"}
        with self.berth_reports(unknown):
            self.check_record_stays(directory, f"{checkpoint} is not on refs/remotes/origin/main")
            self.merge(checkpoint)
            self.check_record_closes(directory, checkpoint)

    def open_phase_with_a_merged_checkpoint(self) -> tuple[Path, str]:
        """Phase 2 is open with an Active record of r2, and main has the checkpoint of its history."""
        directory, checkpoint = self.recorded_checkpoint(self.second)
        phase_reservation._write_state(directory, {  # pyright: ignore[reportPrivateUsage]
            "kind": phase_reservation.ACTIVE, "active_phase_reservation": {
                "reservation_id": "r2", "coordination_run_id": "c2", "phase": "2", "phase_start_head": checkpoint}})
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object], mock.patch.dict(
            os.environ, {"UNIT_HISTORY_DIR": str(self.session / "history")})))
        fields = {"phase_id": "2", "phase_instance_id": "2"}
        events = [{"event_type": "run_started"}, {"event_type": "phase_started", **fields},
                  {"event_type": "checkpoint", "checkpoint_commit": checkpoint, **fields}]
        path = plan_history.run_events_path(self.session)
        path.parent.mkdir(parents=True)
        _ = path.write_text("".join(json.dumps(event) + "\n" for event in events))
        self.merge(checkpoint)
        return directory, checkpoint

    def check_open_phase_closes_only_at_its_checkpoint(self, data: dict[str, object]) -> None:
        directory, checkpoint = self.open_phase_with_a_merged_checkpoint()
        with self.berth_reports(data):
            _ = (self.second / "later.txt").write_text("later\n")
            self.check_record_stays(directory, "has uncommitted changes")
            _ = self.git(self.second, "add", "later.txt")
            _ = self.git(self.second, "commit", "-q", "-m", "later work")
            self.check_record_stays(directory, f"is not its checkpoint {checkpoint}")
            _ = self.git(self.second, "reset", "-q", "--hard", checkpoint)
            self.check_record_closes(directory, checkpoint)

    def test_clear_keeps_an_open_phase_that_edits_again_after_its_checkpoint(self) -> None:
        # List 6219: the old code read only the merged checkpoint and closed the live record of the new edits.
        self.check_open_phase_closes_only_at_its_checkpoint(UNKNOWN_RESERVATION)

    def test_clear_closes_an_open_phase_whose_reservation_was_released(self) -> None:
        # List 6219: the old code refused each open phase here, because no history proved its closure.
        self.check_open_phase_closes_only_at_its_checkpoint({"reservation_id": "r2", "lifecycle": {
            "status": "released_after_checkpoint", "disposition": {"kind": "kept_on_branch"}}})

    def test_clear_keeps_a_released_open_phase_whose_checkpoint_is_not_on_the_target(self) -> None:
        directory, checkpoint = self.open_phase_with_a_merged_checkpoint()
        _ = self.git(self.main, "update-ref", "refs/remotes/origin/main", f"{checkpoint}^")
        with self.berth_reports({"reservation_id": "r2", "lifecycle": {"status": "released_after_checkpoint"}}):
            self.check_record_stays(directory, f"{checkpoint} is not on refs/remotes/origin/main")

    def test_checkout_removal_keeps_an_open_phase_that_edits_again_after_its_checkpoint(self) -> None:
        # List 6219: the old removal closed the live record of the new edits, also when Berth released the checkpoint.
        directory, checkpoint = self.open_phase_with_a_merged_checkpoint()
        released: dict[str, object] = {"reservation_id": "r2", "lifecycle": {
            "status": "released_after_checkpoint", "protected_tip": checkpoint, "disposition": {"kind": "kept_on_branch"}}}
        _ = (self.second / "later.txt").write_text("later\n")
        for data in (UNKNOWN_RESERVATION, released):
            with self.subTest(change="uncommitted", data=data), self.berth_reports(data):
                self.check_removal_refuses(directory, "has uncommitted changes")
        _ = self.git(self.second, "add", "later.txt")
        _ = self.git(self.second, "commit", "-q", "-m", "later work")
        for data in (UNKNOWN_RESERVATION, released):
            with self.subTest(change="committed", data=data), self.berth_reports(data):
                self.check_removal_refuses(directory, f"is not its checkpoint {checkpoint}")
        _ = self.git(self.second, "reset", "-q", "--hard", checkpoint)
        with self.berth_reports(released):
            phase_reservation.release_checkout(self.open_run_owner(), self.second, self.main, confirm_removal=True)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), checkpoint)

    def open_run_owner(self) -> staff.StaffRow:
        return replace(next(row for row in staff.snapshot().rows if row.kind == "unit"), run=staff.OpenRun(self.session))

    def check_removal_refuses(self, directory: Path, reason: str) -> None:
        before = phase_reservation.read_state(directory)
        with self.assertRaisesRegex(phase_reservation.StateRefused, reason):
            phase_reservation.release_checkout(self.open_run_owner(), self.second, self.main, confirm_removal=True)
        self.assertEqual(phase_reservation.read_state(directory), before)

    def test_an_open_phase_with_a_missing_checkout_says_to_finish_the_phase(self) -> None:
        # List 6219: the old clear closed the record, and the old removal closed it too.
        directory, checkpoint = self.open_phase_with_a_merged_checkpoint()
        _ = self.second.rename(self.case / "moved")
        # The recorder can keep a character that the folder name of the phase drops.
        state = self.session / plan_history.STATE_FILENAME
        _ = state.write_text(json.dumps({"open_phases": [{"id": "2!", "instance_id": "2", "status": "active"}]}))
        reason = (f"Phase 2! is open, and its checkout {self.second} is missing. Finish the phase with "
                  + f".*finish-phase --session-dir {self.session} --phase-id '2!' --status completed`, then repeat")
        with self.berth_reports(UNKNOWN_RESERVATION):
            self.check_record_stays(directory, reason)
            self.check_removal_refuses(directory, reason)
            _ = state.write_text(json.dumps({"open_phases": []}))
            self.check_record_closes(directory, checkpoint)

    def test_checkout_removal_keeps_an_open_phase_with_edits_and_no_checkpoint(self) -> None:
        # List 6219: without a checkpoint in the history, the old removal read only the release of Berth.
        directory, tip = self.open_phase_with_a_merged_checkpoint()
        history = plan_history.run_events_path(self.session)
        _ = history.write_text("".join(line for line in history.read_text().splitlines(keepends=True)
                                       if '"checkpoint"' not in line))
        released: dict[str, object] = {"reservation_id": "r2", "lifecycle": {
            "status": "released_after_checkpoint", "protected_tip": tip, "disposition": {"kind": "kept_on_branch"}}}
        before = phase_reservation.read_state(directory)
        _ = (self.second / "later.txt").write_text("later\n")
        for data in (released, RETIRED_ORPHAN):
            with self.subTest(data=data), self.berth_reports(data):
                self.check_removal_refuses(directory, "has uncommitted changes. Finish the phase with .*, then repeat")
        _ = self.git(self.second, "add", "later.txt")
        _ = self.git(self.second, "commit", "-q", "-m", "later work")
        with self.berth_reports(released):
            self.check_removal_refuses(directory, f"is not its checkpoint {tip}")
        # A release without a protected tip needs only a clean checkout.
        with self.berth_reports(RETIRED_ORPHAN):
            phase_reservation.release_checkout(self.open_run_owner(), self.second, self.main, confirm_removal=True)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        # A discard that abandoned the reservation can run again with uncommitted changes.
        phase_reservation._write_state(directory, before)  # pyright: ignore[reportPrivateUsage]
        _ = (self.second / "later.txt").write_text("edited\n")
        abandoned: dict[str, object] = {"reservation_id": "r2", "lifecycle": {
            "status": "released_after_checkpoint", "protected_tip": tip, "disposition": {"kind": "abandoned"}}}
        with self.berth_reports(abandoned):
            phase_reservation.release_checkout(self.open_run_owner(), self.second, self.main, confirm_removal=True)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_clear_keeps_a_record_whose_target_the_board_cannot_name(self) -> None:
        # List 6219: the old code took the production branch, and the reservation can name another target.
        from scripts.lib import berth_board

        directory, checkpoint = self.recorded_checkpoint(self.second)
        self.merge(checkpoint)
        with (self.berth_reports(RETIRED_ORPHAN),
              mock.patch.object(berth_board, "read_board", return_value=berth_board.BoardUnavailable("timed out")),
              mock.patch.object(phase_reservation, "_claim_target", return_value=["--target", "main"])):
            self.check_record_stays(directory, r"is not available \(timed out\). Try again")

    def test_checkout_removal_accepts_another_protected_tip_when_main_has_the_commit(self) -> None:
        # List 6219: Berth protected one commit, the record named another, and neither contained the other.
        directory, checkpoint = self.recorded_checkpoint(self.second)
        owner = replace(next(row for row in staff.snapshot().rows if row.kind == "unit"), run=staff.OpenRun(self.session))
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({"open_phases": []}))
        _ = self.closed_phase_history("2", checkpoint)
        tip = self.git(self.main, "commit-tree", "-p", "main", "-m", "the protected tip", "main^{tree}")
        released: dict[str, object] = {"reservation_id": "r2", "lifecycle": {
            "status": "released_after_checkpoint", "protected_tip": tip, "disposition": {"kind": "integrated"}}}
        before = phase_reservation.read_state(directory)
        with self.berth_reports(released):
            with self.assertRaisesRegex(phase_reservation.StateRefused, f"lifecycle changed. Commit {checkpoint} is not on"):
                phase_reservation.release_checkout(owner, self.second, self.main, confirm_removal=True)
            self.assertEqual(phase_reservation.read_state(directory), before)
            self.merge(checkpoint)
            phase_reservation.release_checkout(owner, self.second, self.main, confirm_removal=True)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), checkpoint)

    def test_checkout_removal_closes_an_open_phase_whose_target_is_not_main(self) -> None:
        directory, checkpoint = self.recorded_checkpoint(self.second)
        owner = replace(next(row for row in staff.snapshot().rows if row.kind == "unit"), run=staff.OpenRun(self.session))
        with self.berth_reports(RETIRED_ORPHAN, target="refs/heads/next"):
            _ = self.git(self.main, "update-ref", "refs/remotes/origin/next", "main")
            with self.assertRaisesRegex(phase_reservation.StateRefused, "still holds a reservation"):
                phase_reservation.release_checkout(owner, self.second, self.main, confirm_removal=True)
            _ = self.git(self.main, "update-ref", "refs/remotes/origin/next", checkpoint)
            phase_reservation.release_checkout(owner, self.second, self.main, confirm_removal=True)
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_release_with_a_missing_checkout_keeps_the_berth_read_error(self) -> None:
        directory, later = self.recorded_checkpoint(self.second)
        gone = self.second / "gone"
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(f"{gone}\n")
        owner = replace(next(row for row in staff.snapshot().rows if row.kind == "unit"), run=staff.OpenRun(self.session))
        earlier = self.git(self.second, "rev-parse", f"{later}~1")
        before = phase_reservation.read_state(directory)
        unread = "Berth cannot read reservation r2: ledger busy"
        for checkpoint, reason in ((earlier, unread), (later, f"{gone} is missing.*{unread}")):
            with (self.subTest(checkpoint=checkpoint),
                  mock.patch.object(phase_reservation, "_berth", return_value={"message": "ledger busy"}),
                  self.assertRaisesRegex(phase_reservation.StateRefused, reason)):
                _ = phase_reservation.release_bound_checkpoint(
                    owner, "2", checkpoint, checkpoint, work=phase_reservation.CheckpointWork(self.session, "2"),
                    repository=self.main)
            self.assertEqual(phase_reservation.read_state(directory), before)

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
        key = work_name.legacy_work_name("director", "1")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(key)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "director", "UNIT_RUN_DIR": str(self.session)}), \
                mock.patch.object(phase_reservation, "check", return_value=answer) as check:
            self.assertEqual(decide(payload), 0)
        check.assert_called_once_with(self.second, ["first.txt"], key)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def test_an_exported_phase_session_id_is_refused_before_berth(self) -> None:
        # A native session with a legacy suffix can cause a second suffix.
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        before = phase_reservation.read_state(directory)
        hook = Path(__file__).resolve().parents[1] / "hooks" / "pre-tool-use-berth.py"
        decide = cast(Callable[[str], int], runpy.run_path(str(hook))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.first), "tool_input": {
            "command": "*** Begin Patch\n*** Add File: first.txt\n+first touch\n*** End Patch\n"}})
        legacy = work_name.legacy_work_name("director", "1")
        suffix = ".phase" + "-"
        refusal = (f"session id {legacy} already holds a {suffix!r} suffix, and each command adds the phase "
                   + "suffix itself; unset {variable}, or set it to the director's id director")
        for variable in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            with self.subTest(variable=variable), \
                    mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "",
                                                 variable: legacy, "UNIT_RUN_DIR": str(self.session)}), \
                    mock.patch.object(phase_reservation, "check") as check:
                self.assertEqual(self.claim("1", self.first),
                                 (2, f"phase_reservation: {refusal.format(variable=variable)}\n"))
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(decide(payload), 0)
                decision = cast(dict[str, dict[str, str]], json.loads(output.getvalue()))["hookSpecificOutput"]
                self.assertEqual(decision["permissionDecision"], "deny")
                self.assertIn(refusal.format(variable=variable), decision["permissionDecisionReason"])
                check.assert_not_called()
                self.assertEqual(phase_reservation.read_state(directory), before)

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

        def claim(_phase: phase_reservation.OpenPhase, _scopes: list[str], _session: str, *,
                  order: phase_reservation.ClaimOrder) -> phase_reservation.CheckAnswer:
            self.assertFalse(order)
            assert_locked()
            return phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", acquisition)

        def write_active(path: Path, phase: str, owned: phase_reservation.Acquisition) -> None:
            assert_locked()
            write(path, phase, owned)

        with mock.patch.object(phase_reservation, "_claim_work", claim), \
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
        config = self.case / "config/build_folders.conf"
        _ = config.write_text("\n".join(line for line in config.read_text().splitlines()
                                        if not line.startswith("repo_word.claude_commands=")) + "\n")
        _ = subprocess.run(["git", "clone", "-q", str(self.first), str(main)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(main), "remote", "set-url", "origin",
                            str(main.parent / "claude.git")], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        source = worktrees.FrozenWorktreeSource(main, phase_reservation.commit_id(main, "HEAD"))
        _ = (worktree_records.state_folder() / "invalid.json").write_text("{")
        owned = worktrees.make("claude", "natedev-board", "owned", source)
        ownerless = worktrees.make("claude", "natedev-board", "ownerless", source)
        foreign = worktrees.make("claude", "natedev-other", "foreign", source)
        for checkout, owner in ((owned, "board"), (ownerless, ""), (foreign, "other")):
            record = worktree_records.read_record(worktree_records.record_file(checkout))
            worktrees.write_record(replace(record, owner=owner))
        record_unit(self, self.session, owned, "1", configuration=self.case / "config", name="board")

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

    def test_checkpoint_claims_every_changed_file_for_an_active_phase(self) -> None:
        directory = phase_reservation.phase_directory(self.session, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        self.assertEqual(self.claim("1", self.first), (0, ""))
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        self.assertTrue(phase_reservation.record_active(directory, held))
        _ = (directory / phase_reservation.FILES_FILE).write_text("first.txt\n")
        _ = (self.first / "first.txt").write_text("first edit")
        _ = subprocess.run(["git", "-C", str(self.first), "add", "first.txt"], check=True)
        _ = (self.first / "later.txt").write_text("later edit")
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held)
        with (mock.patch.object(phase_reservation, "lifecycle", return_value="active"),
              mock.patch.object(phase_reservation, "check", return_value=answer) as check,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(phase_reservation.main(["record-active", "--session-dir", str(self.session),
                                                    "--phase", "1", "--repo", str(self.first)]), 0)
        check.assert_called_once_with(self.first, ["first.txt", "later.txt"], mock.ANY)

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
        key = work_name.legacy_work_name("director", "1")
        self.assertEqual(check.call_args_list, [mock.call(self.first, [changed], key)] * 2)
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"],
                         phase_reservation.AWAITING_FIRST_TOUCH)

    def test_claim_reports_unmapped_and_sibling_reservations(self) -> None:
        phase, sibling = self.phases({"1": self.first, "2": self.first})
        _ = phase_reservation.enroll(phase.directory, phase.phase, "board_ready")
        _ = phase_reservation.enroll(sibling.directory, sibling.phase, "board_ready")
        held = phase_reservation.Acquisition("r1", "c1", phase_reservation.commit_id(self.first, "HEAD"))
        answer = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", held, phase_reservation.LEFT_UNMAPPED)
        args = ["claim", "--session-dir", str(self.session), "--phase", phase.phase, "--repo", str(self.first)]
        with mock.patch.object(phase_reservation, "_claim_work", return_value=answer):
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
                self.assertEqual(environment.get(key), work_name.read_work_name(directory))
                return subprocess.CompletedProcess(command, 0, json.dumps({
                    "status": phase_reservation.CLEAR, "payload": {"data": {"acquisition": held._asdict()}}}), "")
            return original(command, **options)

        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "director", key: work_name.legacy_work_name("director", "2")}), \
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

    def test_attribution_translates_a_saved_worktree_override(self) -> None:
        _ = self.phases({"1": self.first, "2": self.second})
        override = phase_reservation.phase_directory(self.session, "2") / phase_reservation.WORKTREE_FILE
        destination = self.second.with_name("moved")
        _ = self.second.rename(destination)
        with mock.patch.object(worktree_records, "resolve_saved_path", side_effect={
                self.first: self.first, self.second: destination}.__getitem__):
            phases = phase_reservation.open_phases(self.session)
        result = phase_reservation.attribute(phases, ["scripts/direct/verify.sh"], destination)
        self.assertIsInstance(result, phase_reservation.Attribution)
        assert isinstance(result, phase_reservation.Attribution)
        self.assertEqual(result.refused, [])
        self.assertEqual([phase.phase for phase in result.by_phase], ["2"])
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
        from scripts.agents.test_stop_resume import profile_switch_configuration

        configuration = self.session / "config"
        profile_switch_configuration().copy_to(configuration)
        record_unit(self, self.session, self.session, "34h", configuration=configuration)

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
            answer = {"reservation_id": "r1", "lifecycle": {"status": status}}
            with self.subTest(status=status), mock.patch.object(phase_reservation, "_reservation_board_data",
                                                                 return_value=answer):
                code, error = self.run_verb("clear")
                self.assertEqual(code, 2)
                self.assertIn(f"Berth board reports {status or 'no lifecycle'}", error)
                self.assertEqual(self.state(), ACTIVE)
        answer = {"reservation_id": "r1", "lifecycle": {"status": "released_without_checkpoint"}}
        with mock.patch.object(phase_reservation, "_reservation_board_data", return_value=answer) as board:
            self.assertEqual(self.run_verb("clear"), (0, ""))
        self.assertEqual(board.call_args.args[1], "r1")
        self.assertFalse((self.phase_dir() / phase_reservation.STATE_FILE).exists())
        self.assertFalse((self.phase_dir() / phase_reservation.RELEASED_FILE).exists())

    def test_clear_refuses_a_stopped_phase_with_an_unknown_reservation(self) -> None:
        phase = "1479"
        reservation = "01a1db07-5d98-7db1-a59d-f00a68fc4cb9"
        directory = phase_reservation.phase_directory(self.session, phase)
        _ = phase_reservation.enroll(directory, phase, "board_ready")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition(
            reservation, "01a1db07-5d98-7db1-a59d-eff583b49fb7", "a" * 40)))
        history = self.session / "history"
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(history)})))
        events_path = plan_history.run_events_path(self.session)
        events_path.parent.mkdir(parents=True)
        fields = {"phase_id": phase, "phase_instance_id": "work-1"}
        events = [{"event_type": "run_started"}, {"event_type": "phase_started", **fields},
                  {"event_type": "phase_finished", "status": "stopped", **fields}]
        _ = events_path.write_text("".join(json.dumps(event) + "\n" for event in events))
        errors = io.StringIO()
        answer = {"reservation_id": reservation, "status": "unknown_reservation"}
        with (mock.patch.object(phase_reservation, "_reservation_board_data", return_value=answer),
              contextlib.redirect_stderr(errors)):
            self.assertEqual(phase_reservation.main(["clear", "--session-dir", str(self.session),
                                                     "--phase", phase, "--repo", str(self.session)]), 2)
        self.assertIn(f"unknown_reservation for reservation {reservation}. Release proof is missing.", errors.getvalue())
        self.assertTrue((directory / phase_reservation.STATE_FILE).is_file())
        self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def test_committed_then_clear_needs_the_released_checkpoint(self) -> None:
        phase_reservation._write_state(self.phase_dir(), ACTIVE)  # pyright: ignore[reportPrivateUsage]
        phase_reservation.committed(self.phase_dir(), "b" * 40, repo=self.session)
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
        mapping = json.load(open(mapping_path))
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
if sys.argv[1] == "claim":
    print(json.dumps({"status": "claimed", "payload": {"kind": "claim", "data": {
        "reservation_id": "r2", "coordination_run_id": "c2",
        "session_mapping_publication": {"status": "published"}}}}))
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
    case: Path = Path()
    template: Path = Path()
    home: Path = Path()
    fake_tools: dict[str, CodeType] = {}

    @classmethod
    @override
    def setUpClass(cls) -> None:
        """Make the repository, its home worktree and the fake tools once; each test gets a copy at the same path."""
        folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="phase repair "))).resolve()
        cls.case = folder / "case"
        cls.template = folder / "template"
        cls.case.mkdir()
        main = cls.case / "rust" / "fixture"
        with fixture_git_patch(cls.case), mock.patch.dict(
                os.environ, model_worktree_environment(cls.case, cls.case / "config")):
            main.mkdir(parents=True)
            _ = subprocess.run(["git", "-C", str(main), "init", "-q"], check=True, capture_output=True)
            _ = subprocess.run(["git", "-C", str(main), "-c", "user.name=Test",
                                "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty", "-m", "base"],
                               check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            cls.home = make_fixture_worktree(main, "reservation", "home")
        binary = cls.case / "bin"
        binary.mkdir()
        cls.fake_tools = {}
        for name, source in (("cargo-berth", REPAIR_BERTH), ("bash", REPAIR_BOARD_POST)):
            script = binary / name
            _ = script.write_text(source.replace("__PYTHON__", sys.executable))
            script.chmod(0o755)
            cls.fake_tools[name] = compile(script.read_text(), str(script), "exec")
        _ = cls.case.rename(cls.template)

    @override
    def setUp(self) -> None:
        self.root = self.case
        # Git records absolute paths, so the copy goes back to the path where the template was made.
        copy_fixture_snapshot(self.template, self.root)
        self.addCleanup(shutil.rmtree, self.root)
        isolate_fixture_git(self, self.root)
        model = model_worktree_variables(self.root, self.root / "config")
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object], mock.patch.dict(os.environ, model)))
        self.main = self.root / "rust" / "fixture"
        self.repo = self.home
        self.session = self.root / "unit session"
        self.directory = phase_reservation.phase_directory(self.session, "34h")
        self.directory.mkdir(parents=True)
        record_unit(self, self.session, self.repo, "34h", configuration=self.root / "config")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text("a" * 40 + "\n")
        binary = self.root / "bin"
        self.environment = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
                            "CLAUDE_CODE_SESSION_ID": DIRECTOR_SESSION,
                            "REPAIR_BERTH_LOG": str(self.root / "berth.log"),
                            "REPAIR_BOARD": str(self.root / "board.json"),
                            "REPAIR_POST_LOG": str(self.root / "posts.log")}
        self.board({"r1": "active"})
        _ = (self.directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR_SESSION, "34h"))
        self.recorder_phases("34h")
        if not process_boundary_for_case(self):
            self.run_fake_tools_in_process(binary)

    def run_fake_tools_in_process(self, binary: Path) -> None:
        """Run a fake tool that PATH finds in this process, with the argv, environment, output and status of its process."""
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run(command: object, **options: object) -> subprocess.CompletedProcess[str]:
            environment = cast(dict[str, str], options.get("env") or dict(os.environ))
            name = command[0] if isinstance(command, list) and command and isinstance(command[0], str) else ""
            code = self.fake_tools.get(name)
            if code is None or shutil.which(name, path=environment.get("PATH")) != str(binary / name):
                return original(command, **options)
            arguments = cast(list[str], command)[1:]
            module = ModuleType(f"fake {name}")
            module.__file__ = str(binary / name)

            def main() -> int:
                try:
                    exec(code, vars(module))
                except Exception:
                    traceback.print_exc()
                    return 1
                return 0

            return invoke_cli(module, main, arguments, environment, Path(str(options.get("cwd") or Path.cwd())))

        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=run))

    def recorder_phases(self, *phases: str) -> None:
        records = [{"id": phase, "status": "active"} for phase in phases]
        state = cast(dict[str, object], json.loads((self.session / plan_history.STATE_FILENAME).read_text()))
        state["open_phases"] = records
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps(state))

    def test_a_checkpoint_released_phase_cannot_restore_a_live_mapping(self) -> None:
        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        _ = phase_reservation.record_active(self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40))
        phase_reservation.committed(self.directory, "b" * 40, repo=self.repo)
        self.assertTrue(phase_reservation.clear(self.directory, "b" * 40))
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        before = self.record_bytes()
        result = self.repair()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("checkpoint released its reservation", result.stderr)
        self.assertEqual(self.record_bytes(), before)
        self.assertFalse((self.root / "berth.log").exists())
        self.assertFalse((self.root / "posts.log").exists())

    def test_a_finished_phase_cannot_restore_a_live_mapped_reservation(self) -> None:
        self.recorder_phases()
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        result = self.repair()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("finished", result.stderr)
        command = shlex.split(result.stderr.splitlines()[-1])
        self.assertEqual(command, ["python3", str(Path(phase_reservation.__file__).with_name("progress_history.py")),
                                   "start-phase", "--session-dir", str(self.session), "--phase-id", "34h",
                                   "--phase-title", "34h"])
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()),
                         [work_name.WORK_NAME_FILE, phase_reservation.BASELINE_FILE])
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
        if not (ledger / phase_reservation.JOURNAL_FILE).exists():
            self.write_folder_events(*({"op": "claim", "reservation_id": reservation, "worktree_root": str(self.repo)}
                                       for reservation in sessions.values()))

    def write_folder_events(self, *events: dict[str, str]) -> None:
        _ = (self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.JOURNAL_FILE).write_text(
            "".join(json.dumps(event) + "\n" for event in events))

    def repair(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.run_verb("repair", *arguments)

    def run_verb(self, verb: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the verb through main in this process, with the environment and exit status of a script run."""
        command = [verb, "--session-dir", str(self.session), "--phase", "34h", "--repo", str(self.repo), *arguments]
        return invoke_cli(phase_reservation, lambda: phase_reservation.main(command), command, self.environment, Path.cwd())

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
        self.assertEqual(self.record_files(), [work_name.WORK_NAME_FILE, phase_reservation.BASELINE_FILE])
        self.assertFalse((self.root / "posts.log").exists())

    def record_bytes(self) -> dict[str, bytes]:
        """The phase directory's file contents apart from the phase lock."""
        return {name: (self.directory / name).read_bytes() for name in self.record_files()}

    def record_files(self) -> list[str]:
        """The phase directory's files apart from the lock and the kept folder answer, which any read may create."""
        reads = (phase_reservation.BASELINE_FILE + ".lock", phase_reservation.RESERVATION_FOLDER_FILE)
        return sorted(path.name for path in self.directory.iterdir() if path.name not in reads)

    def named_repair_board(self, *, status: str = "active", run: str = "c1",
                           holder: Path | None = None, target_head: str = "a" * 40) -> None:
        # The partial launcher tree imports this module without the board test helpers.
        from scripts.lib.test_berth_board import envelope as board_envelope, snapshot as board_snapshot

        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        self.assertTrue(phase_reservation.record_active(
            self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40)))
        _ = (self.directory / phase_reservation.FILES_FILE).write_text("./new.rs\nmodule/\nmodule/nested/file.rs\n")
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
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

    def test_repair_to_accepts_a_codex_director(self) -> None:
        self.named_repair_board()
        director = fixture_member("showrunner", name="codex-director").current_session
        # Work with no saved name uses the caller to select its key from the keys of two directors.
        (self.directory / work_name.WORK_NAME_FILE).unlink(missing_ok=True)
        self.map_sessions({work_name.legacy_work_name(session, "34h"): "r1"
                           for session in (director, "former-session")})
        self.environment.update({"CODEX_THREAD_ID": director, "CLAUDE_CODE_SESSION_ID": ""})
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        active = cast(dict[str, object], self.state()["active_phase_reservation"])
        self.assertEqual(active["reservation_id"], "r2")

    @process_boundary
    def test_repair_to_makes_no_release_call(self) -> None:
        self.named_repair_board()
        result = self.repair("--to", "r2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [cast(list[str], json.loads(line)) for line in
                 (self.root / "berth.log").read_text().splitlines()]
        self.assertEqual(calls, [
            ["board", "--json"], ["board", "--reservation", "r2", "--json"],
            ["check", "--reservation", "r2", "--path", "file:new.rs", "--json"]])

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

    def test_repair_to_reports_a_visible_record_after_directory_sync_fails(self) -> None:
        self.named_repair_board()
        with mock.patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture sync failure")):
            failure = self.repair("--to", "r2")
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
        session = work_name.legacy_work_name(DIRECTOR_SESSION, "34h")
        for path in ("unreserved.rs", "modules/file.rs", "new.rs/"):
            with self.subTest(path=path):
                _ = (self.directory / phase_reservation.FILES_FILE).write_text(
                    f"new.rs\nmodule/\n{path}\nother.rs\n")
                self.assert_named_repair_refused(f"reservation r2 does not cover {path!r}")
                self.assertEqual(phase_reservation.session_reservation(self.repo, session), ("r1", "c1"))

    # The patched os.replace must not reach the fake cargo-berth, so it runs as its own process.
    @process_boundary
    def test_repair_to_reports_a_mapped_target_after_replace_fails(self) -> None:
        self.named_repair_board()
        record = self.directory / phase_reservation.STATE_FILE
        before = record.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("fixture replace failure")):
            failure = self.repair("--to", "r2")
        self.assertEqual(record.read_bytes(), before)
        session = work_name.legacy_work_name(DIRECTOR_SESSION, "34h")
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

    # The patched os.replace must not reach the fake cargo-berth, so it runs as its own process.
    @process_boundary
    def test_repair_to_logs_one_switch_after_a_failed_replace(self) -> None:
        self.named_repair_board()
        log = self.directory / phase_reservation.REPAIRS_FILE
        with mock.patch.object(os, "replace", side_effect=OSError("fixture replace failure")):
            failure = self.repair("--to", "r2")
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
        session = work_name.legacy_work_name(DIRECTOR_SESSION, "34h")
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
        session = work_name.legacy_work_name(DIRECTOR_SESSION, "34h")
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
                    failure = self.repair("--to", "r2")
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
        session = work_name.legacy_work_name(DIRECTOR_SESSION, "34h")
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
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r2"})
        self.assert_named_repair_refused("r2 belongs to another coordination run")

    def test_repair_to_refuses_a_reservation_for_another_worktree(self) -> None:
        other = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=other)
        self.assert_named_repair_refused("r2 belongs to another worktree")

    def test_repair_to_moves_the_phase_to_the_worktree_of_the_target(self) -> None:
        other = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board(holder=other)
        # The phase baseline names a commit that the moved worktree also holds.
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(phase_reservation.commit_id(other, "HEAD") + "\n")
        result = self.repair("--to", "r2", "--repo", str(other))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(phase_reservation.phase_worktree(self.directory).root.resolve(), other.resolve())
        self.assertEqual(cast(dict[str, object], self.state()["active_phase_reservation"])["reservation_id"], "r2")
        self.assertEqual(self.repair("--to", "r2", "--repo", str(other)).returncode, 0)
        self.assertEqual(phase_reservation.phase_worktree(self.directory).root.resolve(), other.resolve())

    def test_repair_to_refuses_a_move_that_the_target_does_not_hold(self) -> None:
        other = make_fixture_worktree(self.main, "reservation", "p2")
        self.named_repair_board()
        self.assert_named_repair_refused("r2 belongs to another worktree", arguments=("--repo", str(other)))
        self.assertNotEqual(phase_reservation.phase_worktree(self.directory).root.resolve(), other.resolve())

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
        phase_reservation.committed(self.directory, "b" * 40, repo=self.repo)
        self.assert_named_repair_refused("checkpoint release confirmation is pending")

    @process_boundary
    def test_a_lost_record_is_restored_from_the_live_phase_mapping_and_logged(self) -> None:
        source = work_name.legacy_work_name(DIRECTOR_SESSION, "34h")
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
        doc = self.main / "reservation-production.md"
        _ = doc.write_text("# Production — reservation\n")
        _ = fixture_member("showrunner", name="reservation", doc=staff.LiveDoc("natedev", doc))
        branch = subprocess.run(["git", "-C", str(self.main), "branch", "--show-current"], check=True,
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()
        head = phase_reservation.commit_id(self.repo, "HEAD")
        name = work_name.make_work_name("reservation", datetime(2026, 12, 5, tzinfo=timezone.utc), ())
        _ = (self.directory / work_name.WORK_NAME_FILE).write_text(name)
        self.environment["REPAIR_CLAIM_HEAD"] = head
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(head + "\n")
        _ = (self.directory / phase_reservation.BASELINE_STATUS_FILE).write_text("?? existing.txt\n")
        _ = (self.directory / phase_reservation.FILES_FILE).write_text("changed.txt\n")
        for status in phase_reservation.CHECKPOINT_RELEASED:
            for mapping, post_failure in (({}, False), ({name: "r1"}, False), ({}, True)):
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
                    self.assertEqual([call for call in calls if call[0] == "claim"],
                                     [["claim", "--target", branch, "--head", head,
                                       "--path", "file:changed.txt", "--json"]])
                    self.assertEqual({name: (self.directory / name).read_bytes() for name in kept}, kept)
                    self.assertEqual((self.directory / phase_reservation.REPAIRS_FILE).read_text().splitlines(), lines)
                    self.assertEqual((self.root / "posts.log").read_text().splitlines(), posts)

    def test_an_active_record_without_checkpoint_release_proof_keeps_its_files(self) -> None:
        for case in ("release_marker", "unreadable_board", "released", "outstanding", "unknown", "finished_phase", "unreadable_mapping"):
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
                    self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r2"})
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
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        self.board({"r1": "released"})
        self.assert_reopen_refusal(self.repair())

    def test_a_test_can_not_write_a_live_run_folder(self) -> None:
        # List 6018: a probe wrote the phase record of a live run. The child has a private session root, as in a gate.
        root, private = self.root / "sessions", self.root / "private"
        program = """import sys
from pathlib import Path
from scripts.direct import phase_reservation
phase_reservation.enroll(Path(sys.argv[1]), "34h", "board_ready")
"""
        environment = {**os.environ, "DEVTOOLS_TEST_LIVE_SESSIONS": str(root), session_folder.ROOT_ENV: str(private)}
        unit, old = root / "one" / session_folder.UNIT, root / "two" / session_folder.RUN / "id"
        unit.mkdir(parents=True)
        _ = (unit / plan_history.STATE_FILENAME).write_text(json.dumps(
            {recorder_state.WORK_NAMES_KEY: {"3": "plan-phase-3", "l7-part": "L7/part"}}))
        for directory, refused in ((unit / phase_reservation.PHASES_DIR / "34h", True), (unit / session_folder.TEMP / "phase", False),
                                   (old / phase_reservation.PHASES_DIR / "34h", True), (old / session_folder.TEMP / "phase", False),
                                   # The phase folders and the temporary folders of an older session are beside the run folder.
                                   (unit.parent / "plan-phase-3", True), (unit.parent / "L7/part", True),
                                   (unit.parent / "tmpabc123", False), (unit.parent / "claude-1000/probe", False)):
            directory.mkdir(parents=True)
            with self.subTest(directory=directory), private_report():
                result = subprocess.run([sys.executable, "-c", program, str(directory)], cwd=Path(__file__).resolve().parents[2],
                                        env=environment, capture_output=True, text=True, check=False)
                self.assertEqual("Unsafe message write" in result.stderr, refused, result.stderr)
                self.assertEqual((directory / phase_reservation.STATE_FILE).exists(), not refused)

    def test_the_write_guard_keeps_the_configured_session_root(self) -> None:
        # The child names its live root from the settings of the checkout, so this process reads the same folder.
        settings = Path(__file__).resolve().parents[2] / "config"
        with mock.patch.dict(os.environ, {"HOME": pwd.getpwuid(os.getuid()).pw_dir, "CONF_DIR": str(settings)}):
            _ = os.environ.pop(session_folder.ROOT_ENV, None)
            configured = session_folder.configured_root().resolve()
        with mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(self.root / "private")}):
            child = subprocess.run([sys.executable, "-c", "import os; print(os.environ['DEVTOOLS_TEST_LIVE_SESSIONS'])"],
                                   capture_output=True, text=True, check=True)
        self.assertEqual(child.stdout.strip(), str(configured))

    def test_repair_takes_only_a_mapped_reservation_of_its_own_folder(self) -> None:
        # List 6018: the ad hoc phase moved to a new folder, and repair wrote the reservation of the old one.
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        other = self.root / "other folder"
        claim = {"op": "claim", "reservation_id": "r1", "worktree_root": str(other)}
        before = self.record_bytes()
        self.write_folder_events(claim)
        result = self.repair()
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertIn(f"belongs to {other}, not to {self.repo}", result.stderr)
        self.assertEqual(self.record_bytes(), before)
        self.assertFalse((self.root / "posts.log").exists())
        for op, field in (("relocate_worktree", "current_root"), ("rebind_worktree", "current_worktree_root")):
            with self.subTest(op=op):
                self.write_folder_events(claim, {"op": op, "reservation_id": "r1", field: str(self.repo)},
                                         {"op": "widen", "reservation_id": "r1"})
                self.assertEqual(self.repair().returncode, 0)
                self.assertEqual(self.state(), ACTIVE)
                (self.directory / phase_reservation.STATE_FILE).unlink()

    def test_repair_without_a_journal_folder_reads_the_board_and_leaves_no_refused_edit(self) -> None:
        self.named_repair_board()
        board, state = self.root / "board.json", self.directory / phase_reservation.STATE_FILE
        kept = self.directory / phase_reservation.RESERVATION_FOLDER_FILE
        journal = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.JOURNAL_FILE
        no_folder, own = journal.read_text(), board.read_text()
        other = self.root / "other folder"
        envelope = cast(dict[str, object], json.loads(own))
        data = cast(dict[str, object], cast(dict[str, object], envelope["payload"])["data"])
        target, = cast(list[dict[str, list[dict[str, dict[str, object]]]]], data["targets"])
        target["reservations"][0]["holder"]["worktree_root"] = str(other)
        phase = phase_reservation.OpenPhase("34h", self.directory, phase_reservation.phase_worktree(self.directory))
        boards = (("this folder", own, 0), ("another folder", json.dumps(envelope), 2), ("no folder", '{"r1": "active"}', 0))
        for text in (None, "", '{"reservation_id": "r1", damaged\n', no_folder):
            for holder, content, code in boards:
                with self.subTest(journal=text, holder=holder):
                    state.unlink(missing_ok=True)
                    kept.unlink(missing_ok=True)
                    journal.unlink(missing_ok=True)
                    if text is not None:
                        _ = journal.write_text(text)
                    _ = board.write_text(content)
                    with mock.patch.dict(os.environ, self.environment):
                        self.assertEqual(phase_reservation.enrolled_phases([phase], self.repo, DIRECTOR_SESSION), [phase])
                        result = self.repair()
                        self.assertEqual(result.returncode, code, result.stderr)
                        self.assertEqual(state.exists(), code == 0)
                        # The edit after a refused repair does not report the lost record again.
                        self.assertEqual(phase_reservation.enrolled_phases([phase], self.repo, DIRECTOR_SESSION),
                                         [phase] if code == 0 else [])

    def test_the_kept_folder_follows_the_journal_and_the_mapping(self) -> None:
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        first, second, third = (self.root / name for name in ("first", "second", "third"))
        journal = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.JOURNAL_FILE

        def claim(reservation: str, root: Path) -> dict[str, str]:
            return {"op": "claim", "reservation_id": reservation, "worktree_root": str(root)}

        def folder(reservation: str = "r1") -> Path | None:
            return phase_reservation._reservation_folder(self.repo, reservation, self.directory)  # pyright: ignore[reportPrivateUsage]

        self.write_folder_events(claim("r1", first), claim("r2", third))
        with journal.open("a") as added:
            _ = added.write('{"reservation_id": "r1", "op": "claim", damaged\n')
        self.assertEqual(folder(), first, "a damaged line must not drop the folder of an earlier line")
        with mock.patch.object(json, "loads", wraps=json.loads) as loads:
            self.assertEqual(folder(), first)
        self.assertEqual(loads.call_count, 1, "the next edit reads only the kept answer")
        with journal.open("a") as added:
            _ = added.write(json.dumps({"op": "relocate_worktree", "reservation_id": "r1", "current_root": str(second)}) + "\n")
        self.assertEqual(folder(), second, "a move changes the kept answer")
        self.assertEqual(folder("r2"), third, "a new mapping does not take the kept answer")
        replacement = journal.with_suffix(".new")
        _ = replacement.write_text(json.dumps(claim("r2", first)) + "\n")
        _ = replacement.replace(journal)
        self.assertEqual(folder("r2"), first, "a new journal file is read in full")
        journal.unlink()
        self.assertEqual(folder("r2"), first, "an unreadable journal keeps the answer")
        # The compaction of cargo-berth removes the claim of an expired reservation.
        _ = replacement.write_text(json.dumps(claim("r1", second)) + "\n")
        _ = replacement.replace(journal)
        for read in ("first", "next"):
            with self.subTest(read=read):
                self.assertIsNone(folder("r2"), "a new journal file without the claim ends the kept answer")
        with journal.open("a") as added:
            _ = added.write(json.dumps(claim("r2", third)) + "\n")
        self.assertEqual(folder("r2"), third, "a later event gives the folder again")

    def test_a_waiting_phase_does_not_hold_the_reservation_of_its_earlier_folder(self) -> None:
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        _ = (self.directory / phase_reservation.FILES_FILE).write_text("new.rs\n")
        head = phase_reservation.commit_id(self.repo, "HEAD")
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text(head + "\n")
        self.environment["REPAIR_CLAIM_HEAD"] = head
        for folder, reservation in ((self.root / "other folder", "r2"), (self.repo, "r1")):
            with self.subTest(folder=folder.name):
                for name in (phase_reservation.STATE_FILE, phase_reservation.RESERVATION_FOLDER_FILE):
                    (self.directory / name).unlink(missing_ok=True)
                _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
                self.write_folder_events({"op": "claim", "reservation_id": "r1", "worktree_root": str(folder)})
                result = self.run_verb("claim")
                self.assertIn(f"Active, reservation {reservation}", result.stdout, result.stderr)

    def test_an_existing_live_active_record_is_preserved_byte_for_byte(self) -> None:
        path = self.directory / phase_reservation.STATE_FILE
        original = json.dumps(ACTIVE, indent=2) + "\n"
        _ = path.write_text(original)
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "another"})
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
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        sibling = phase_reservation.phase_directory(self.session, "35")
        _ = phase_reservation.enroll(sibling, "35", "board_ready")
        self.recorder_phases("34h", "35")
        self.assertEqual(self.repair().returncode, 0)
        self.assertEqual(self.state(), ACTIVE)
        self.assertEqual(phase_reservation.read_state(sibling),
                         {"kind": "enrolled_awaiting_first_touch", "phase": "35"})

    def test_a_missing_baseline_or_unreadable_board_never_creates_an_active_record(self) -> None:
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
        (self.directory / phase_reservation.BASELINE_FILE).unlink()
        self.assertEqual(self.repair().returncode, 2)
        self.assertEqual(self.record_files(), [work_name.WORK_NAME_FILE])
        _ = (self.directory / phase_reservation.BASELINE_FILE).write_text("a" * 40)
        _ = (self.root / "board.json").write_text("not JSON")
        self.assert_reopen_refusal(self.repair())

    def test_a_released_phase_mapping_does_not_adopt_the_directors_different_reservation(self) -> None:
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "released-phase", DIRECTOR_SESSION: "r1"})
        self.assert_reopen_refusal(self.repair())

    def test_pending_checkpoint_release_proof_is_not_overwritten_by_repair(self) -> None:
        _ = phase_reservation.enroll(self.directory, "34h", "board_ready")
        self.assertTrue(phase_reservation.record_active(self.directory, phase_reservation.Acquisition("r1", "c1", "a" * 40)))
        phase_reservation.committed(self.directory, "b" * 40, repo=self.repo)
        original = (self.directory / phase_reservation.STATE_FILE).read_bytes()
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r1"})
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
        self.map_sessions({work_name.legacy_work_name(DIRECTOR_SESSION, "34h"): "r2"})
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
                    checkpoints.append(worker.submit(phase_reservation.committed, self.directory, "b" * 40,
                                                     repo=self.repo))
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
if sys.argv[1] in ("check", "claim"):
    print(json.dumps({"status": "unconfigured"}))
elif sys.argv[1:] == ["board", "--json"]:
    print(os.environ["HELD_HOLDER_BOARD"])
elif sys.argv[1] == "release":
    if path := os.environ.get("HELD_BERTH_KEY_LOG"):
        with open(path, "a") as keys:
            keys.write(json.dumps([sys.argv[2], os.environ.get("CARGO_BERTH_SESSION_ID")]) + "\n")
    if board.get("refuse"):
        print(json.dumps({"message": "ledger busy"}))
        sys.exit(6)
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    board[sys.argv[2]] = {"status": "released_after_checkpoint", "protected_tip": head}
    json.dump(board, open(os.environ["HELD_BOARD"], "w"))
    print(json.dumps({"payload": {"data": {"status": "checkpointed"}}}))
else:
    reservation = sys.argv[3]
    path = {"r1": "src/one.py", "r2": "src/two.py"}.get(reservation, "")
    data = {"reservation_id": reservation, "lifecycle": board.get(reservation, {"status": "active"}),
            "race_extent": {"status": "editing", "scopes": [{"kind": "file", "path": path}]}}
    print(json.dumps({"payload": {"data": data}}))
'''


@final
class LiveRunTests(unittest.TestCase):
    """List 6018: a probe from a worktree wrote the phase record of a live run."""
    sessions: Path = Path()
    runs: tuple[Path, ...] = ()
    code: Path = Path(__file__).resolve().parents[2]
    installed: Path = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude"

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sessions = sessions = root / "sessions"
        self.runs = sessions / "one" / "unit", sessions / "two" / "run" / "id"
        for run in self.runs:
            run.mkdir(parents=True)
        (root / "config").mkdir()
        _ = (root / "config/build_folders.conf").write_text(f"roots.session={sessions}\n")
        _ = self.enterContext(mock.patch.object(conf, "repository_root", return_value=root))
        self.use_session_root(sessions)

    def use_session_root(self, root: Path) -> None:
        _ = self.enterContext(cast(contextlib.AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)})))

    def files(self) -> dict[Path, str]:
        """Each path under the live session root, with the text of each file."""
        return {path: path.read_text() if path.is_file() else "" for path in self.sessions.rglob("*")}

    def as_code(self, root: Path) -> None:
        _ = self.enterContext(mock.patch.object(phase_reservation, "_code_root", return_value=root))

    def enroll(self, run: Path) -> tuple[int, str]:
        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            code = phase_reservation.main(["enroll", "--board", "board_ready", "--session-dir", str(run), "--phase", "34h"])
        return code, errors.getvalue()

    def assert_writes(self, run: Path) -> None:
        self.assertEqual(self.enroll(run), (0, ""))
        self.assertTrue((phase_reservation.phase_directory(run, "34h") / phase_reservation.STATE_FILE).is_file())

    def test_each_command_of_worktree_code_refuses_a_live_run(self) -> None:
        self.as_code(self.code)
        script = self.code / "scripts/direct/phase_reservation.py"
        commit = ["--commit", "HEAD"]
        verbs = {"record-active": [], "claim": ["--repo", str(self.code)], "repair": ["--repo", str(self.code)],
                 "enroll": ["--board", "board_ready"], "committed": commit, "clear": [],
                 "release-held": ["--ticket", "1", "--merged", "HEAD"], "drift": ["--reservation", "r1"],
                 "release": ["--reservation", "r1"], "release-adhoc-edit": commit, "migrate-work-names": ["--apply"],
                 "release-checkpoint": commit}
        _ = self.enterContext(mock.patch.object(phase_reservation, "_phase_owner_binding",
                                                return_value={"work": {"home": str(self.code)}}))
        for run in self.runs:
            directory = phase_reservation.phase_directory(run, "34h")
            directory.mkdir(parents=True)
            _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(ACTIVE))
            owner = mock.Mock(kind="test_unit", run=staff.OpenRun(run))
            record = mock.Mock(by_current_session=mock.Mock(return_value=owner))
            for read in ("snapshot", "local_snapshot"):
                _ = self.enterContext(mock.patch.object(staff, read, return_value=record))
            before = self.files()
            for verb, options in verbs.items():
                arguments = [verb, *options]
                if verb != "release-checkpoint":
                    arguments += ["--session-dir", str(run)]
                if verb not in ("release-adhoc-edit", "migrate-work-names"):
                    arguments += ["--phase", "34h"]
                errors = io.StringIO()
                with (self.subTest(run=run, verb=verb), mock.patch.object(sys, "argv", [str(script), *arguments]),
                      mock.patch("subprocess.run", side_effect=AssertionError("a program started")),
                      contextlib.redirect_stderr(errors)):
                    self.assertEqual(phase_reservation.main(arguments), 2)
                    self.assertIn(f"{run} is a live run folder, and the code in {self.code} must not write there", errors.getvalue())
                    self.assertIn(shlex.join([str(self.installed / "scripts/lib/py"),
                                              str(self.installed / "scripts/direct/phase_reservation.py"), *arguments]), errors.getvalue())
                    self.assertIn(f"closed_copy.py --session-dir {run} ", errors.getvalue())
                    self.assertEqual(self.files(), before)

    def test_a_name_migration_without_apply_reads_a_live_run(self) -> None:
        self.as_code(self.code)
        errors = io.StringIO()
        with (mock.patch.object(staff, "snapshot"), contextlib.redirect_stderr(errors),
              mock.patch.object(phase_reservation, "_run_unit", side_effect=phase_reservation.StateRefused("the read started"))):
            _ = phase_reservation.main(["migrate-work-names", "--session-dir", str(self.runs[0])])
        self.assertIn("the read started", errors.getvalue())

    def test_each_function_of_worktree_code_refuses_a_live_phase_folder(self) -> None:
        def lock(directory: Path) -> None:
            with phase_reservation.phase_lock(directory):
                pass

        self.as_code(self.code)
        run = self.runs[0]
        unit = run.parent
        _ = (run / plan_history.STATE_FILENAME).write_text(json.dumps(
            {recorder_state.WORK_NAMES_KEY: {"3": "plan-phase-3", "l7": "L7", "l7-part": "L7/part"}}))
        # The recorder saved no name for the first two phases.
        directories = [phase_reservation.phase_directory(run, phase) for phase in ("34h", "l8-new", "3", "l7-part")]
        self.assertEqual(directories, [unit / name for name in ("task-34h", "L8", "plan-phase-3", "L7/part")])
        link = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "link"
        link.symlink_to(unit)
        directories += [link / "task-34h", run / phase_reservation.PHASES_DIR / "34h"]
        (unit / "task-out").symlink_to(self.enterContext(tempfile.TemporaryDirectory()))
        # The recorder replaced the saved name of this folder.
        renamed = unit / "first-phase-8"
        renamed.mkdir()
        _ = (renamed / work_record.FILE).write_text("{}")
        directories += [unit / "task-out", renamed]
        writers: dict[str, Callable[[Path], object]] = {
            "enroll": lambda directory: phase_reservation.enroll(directory, "34h", "board_ready"),
            "phase_lock": lock,
            "_save_instance_name": lambda directory: phase_reservation._save_instance_name(  # pyright: ignore[reportPrivateUsage]
                directory, "instance", "key"),
            "_write_state": lambda directory: phase_reservation._write_state(  # pyright: ignore[reportPrivateUsage]
                directory, ACTIVE),
            "release_held": lambda directory: phase_reservation.release_held(directory, "1", "HEAD")}
        before = self.files()
        _ = self.enterContext(mock.patch("subprocess.run", side_effect=AssertionError("a program started")))
        for root in (self.sessions, link.parent):
            self.use_session_root(root)
            for directory in directories:
                for name, write in writers.items():
                    with (self.subTest(root=root, directory=directory, name=name),
                          self.assertRaisesRegex(phase_reservation.StateRefused, f"^{re.escape(str(run))} is a live run folder")):
                        _ = write(directory)
                phase_reservation._keep_folder(  # pyright: ignore[reportPrivateUsage]
                    directory, "r1", phase_reservation._KeptFolder())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.files(), before)

    def test_an_unreadable_recorder_state_refuses_a_folder_beside_the_run(self) -> None:
        self.as_code(self.code)
        run = self.runs[0]
        for state in ("", "{", '{"phase_last_percent": {}}'):
            _ = (run / plan_history.STATE_FILENAME).write_text(state)
            with (self.subTest(state=state),
                  self.assertRaisesRegex(phase_reservation.StateRefused, f"^{re.escape(str(run))} is a live run folder")):
                _ = phase_reservation.enroll(run.parent / "first-phase-8", "8", "board_ready")

    def test_a_stop_of_a_live_phase_prints_the_refusal_and_starts_no_program(self) -> None:
        self.as_code(self.code)
        run = self.runs[0]
        directory = phase_reservation.phase_directory(run, "34h")
        directory.mkdir()
        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(ACTIVE))
        before = self.files()
        errors = io.StringIO()
        with (mock.patch("subprocess.run", side_effect=AssertionError("a program started")),
              contextlib.redirect_stderr(errors)):
            phase_reservation.release_stopped(directory)
        self.assertIn(f"{run} is a live run folder", errors.getvalue())
        self.assertEqual(self.files(), before)

    def test_installed_code_and_the_list_copy_write_a_live_run(self) -> None:
        from scripts.list_copy.box import INSTALLED, REAL_CODE

        for run, root in zip(self.runs, (INSTALLED.resolve(), REAL_CODE), strict=True):
            with self.subTest(root=root), mock.patch.object(phase_reservation, "_code_root", return_value=root):
                self.assert_writes(run)

    def test_worktree_code_writes_a_private_run_and_the_temporary_folder_of_a_run(self) -> None:
        self.as_code(self.code)
        private = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # The temporary folders of an older session are beside the run folder.
        unit = self.runs[0].parent
        for run in (private, self.runs[0] / session_folder.TEMP / "probe", unit / "tmpabc123", unit / "claude-1000/probe"):
            with self.subTest(run=run):
                self.assert_writes(run)

    def test_a_script_pin_has_the_rights_of_its_checkout(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "verify-scripts.one"
        source = folder / "scripts/direct/phase_reservation.py"
        source.parent.mkdir(parents=True)
        for repository, refused in ((self.installed, False), (self.code, True)):
            _ = (folder / ".verify-source").write_bytes(f"{repository}\0one\0".encode())
            pin = {"VERIFY_SCRIPT_PIN": str(folder), "VERIFY_SCRIPT_REPO": str(repository), "VERIFY_SCRIPT_COMMIT": "one",
                   "VERIFY_SCRIPT_PIN_IDENTITY": ""}
            with (self.subTest(repository=repository), mock.patch.object(phase_reservation, "__file__", str(source)),
                  mock.patch.dict(os.environ, pin)):
                self.assertEqual(self.enroll(self.runs[0])[0], 2 if refused else 0)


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
        directory = phase_reservation.phase_directory(self.session, "34h")
        phase_reservation._write_state(directory, ACTIVE)  # pyright: ignore[reportPrivateUsage]
        _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name("fixture", "34h"))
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

    def holders(self, roots: dict[str, Path]) -> None:
        from scripts.lib.test_berth_board import envelope, snapshot

        full = envelope(populated=False)
        data = cast(dict[str, object], cast(dict[str, object], full["payload"])["data"])
        rows: list[dict[str, object]] = []
        for reservation, root in roots.items():
            entry = snapshot(reservation)
            cast(dict[str, object], entry["holder"])["worktree_root"] = str(root)
            rows.append(entry)
        data["targets"] = [{"reservations": rows}]
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HELD_HOLDER_BOARD": json.dumps(full)})))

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

    def test_first_claim_fills_an_empty_bound_key_once(self) -> None:
        source = staff.native_id(fixture_runtime_id("empty-key-source"))
        destination = staff.native_id(fixture_runtime_id("empty-key-destination"))
        owner = staff.StaffRow(staff.native_id(fixture_runtime_id("empty-key-owner")), "test_unit",
                              "i1716-empty-key", staff.StaffRoot(), current_session=source,
                              ownership=staff.RecordedOwnership(1, "claude", "natedev", fenced=True),
                              run=staff.OpenRun(self.session), worktree=staff.PresentWorktree("natedev", self.repo))
        directory = phase_reservation.phase_directory(self.session, "34h")
        (directory / phase_reservation.STATE_FILE).unlink()
        (directory / work_name.WORK_NAME_FILE).unlink()
        _ = phase_reservation.enroll(directory, "34h", "board_ready")
        _ = (directory / phase_reservation.FILES_FILE).write_text("new.txt\n")
        start = datetime(2026, 12, 5, 12, 13, 7, tzinfo=timezone.utc)
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({
            "owner_staff_id": owner.id, "open_phases": [{"id": "34h", "instance_id": "instance-34h",
                                                        "status": "active", "started_at": start.timestamp()}],
        }))
        handoff = phase_reservation.capture_phase_handoff(owner)
        assert handoff is not None
        self.assertEqual(handoff["phases"]["instance-34h"]["key"], "")
        phase_reservation.bind_phase_handoff(owner, destination, "switch", handoff)
        successor = replace(owner, current_session=destination, ownership=staff.RecordedOwnership(2, "codex", "natedev"))
        record = staff.StaffSnapshot((successor,))
        expected = work_name.make_work_name(owner.name, start, ())
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        keys: list[str] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[:2] != ["cargo-berth", "claim"]:
                return original(command, **options)
            keys.append(cast(dict[str, str], options["env"])[work_name.SESSION_ENVIRONMENT])
            return subprocess.CompletedProcess(command, 0, '{"status":"unconfigured"}', "")

        with (mock.patch.object(staff, "snapshot", return_value=record),
              mock.patch.object(staff, "local_snapshot", return_value=record),
              mock.patch.object(staff, "record_path", return_value=self.root / "staff.json"),
              mock.patch.dict(os.environ, {"HOME": str(self.root), "CODEX_THREAD_ID": destination,
                                           phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"}),
              mock.patch.object(phase_reservation, "_require_model_worktree"),
              mock.patch.object(subprocess, "run", side_effect=run)):
            output, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                result = phase_reservation.main(["claim", "--session-dir", str(self.session), "--phase", "34h",
                                                 "--repo", str(self.repo)])
            self.assertEqual(result, 0, errors.getvalue())
            self.assertEqual(keys, [expected])
            self.assertEqual(phase_reservation.phase_berth_session(self.session, destination, "34h"), expected)
            _ = (directory / work_name.WORK_NAME_FILE).write_text("different-name")
            with self.assertRaisesRegex(phase_reservation.StateRefused, "does not match the verified bound key"):
                _ = phase_reservation.phase_berth_session(self.session, destination, "34h")

    def test_profile_handoff_keeps_two_reservations_and_releases_them_in_reverse_order(self) -> None:
        from scripts.herdr import worker_panes
        from scripts.production import merge_checkpoint, production_doc

        source = staff.native_id(fixture_runtime_id("phase-handoff-source"))
        destination = staff.native_id(fixture_runtime_id("phase-handoff-destination"))
        owner = staff.StaffRow(staff.native_id(fixture_runtime_id("phase-handoff-owner")), "test_unit",
                              "i1716-gomez-3-berth", staff.StaffRoot(), current_session=source,
                              ownership=staff.RecordedOwnership(1, "claude", "natedev", fenced=True),
                              run=staff.OpenRun(self.session), worktree=staff.PresentWorktree("natedev", self.repo))
        self.session.mkdir(exist_ok=True)
        recorder = self.session / plan_history.STATE_FILENAME
        open_phases = [{"id": name, "instance_id": f"instance-{name}", "status": "active"} for name in ("34h", "35")]
        _ = recorder.write_text(json.dumps({"owner_staff_id": owner.id, "open_phases": open_phases}))
        phase_key = work_name.legacy_work_name(source, "35")
        for name, reservation, run in (("34h", "r1", "c1"), ("35", "r2", "c2")):
            directory = phase_reservation.phase_directory(self.session, name)
            directory.mkdir(parents=True, exist_ok=True)
            _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps({
                "kind": phase_reservation.ACTIVE, "active_phase_reservation": {
                    "phase": name, "reservation_id": reservation, "coordination_run_id": run,
                    "phase_start_head": self.checkpoint}}))
            _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.checkpoint + "\n")
            _ = (directory / work_name.WORK_NAME_FILE).write_text(source if name == "34h" else phase_key)
        second = phase_reservation.phase_directory(self.session, "35")
        later_checkpoint = self.commit("phase 35 checkpoint")
        phase_reservation.committed(second, later_checkpoint, repo=self.repo)
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        mapping = ledger / phase_reservation.SESSION_MAP_FILE
        identities = {
            source: {"reservation_id": "r1", "coordination_run_id": "c1"},
            phase_key: {"reservation_id": "r2", "coordination_run_id": "c2"}}
        _ = mapping.write_text(json.dumps({"identities": identities}))
        other = self.root / "other checkout"
        _ = subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(other)],
                           capture_output=True, check=True)
        self.holders({"r1": self.repo, "r2": other})
        with self.assertRaisesRegex(phase_reservation.StateRefused, "holder does not match reservation r2"):
            _ = phase_reservation.capture_phase_handoff(owner)
        self.holders({"r1": self.repo, "r2": self.repo})
        handoff = phase_reservation.capture_phase_handoff(owner)
        assert handoff is not None
        self.assertEqual([(name, phase["key"], phase["coordination_run"], phase["state"])
                          for name, phase in handoff["phases"].items()], [
                             ("instance-34h", source, "c1", phase_reservation.ACTIVE),
                             ("instance-35", phase_key, "c2", phase_reservation.PENDING)])
        reopened = [{**open_phases[0], "instance_id": "reopened-34h"}, open_phases[1]]
        _ = recorder.write_text(json.dumps({"owner_staff_id": owner.id, "open_phases": reopened}))
        with self.assertRaisesRegex(phase_reservation.StateRefused, "saved phase reservations changed"):
            phase_reservation.bind_phase_handoff(owner, destination, "operation", handoff)
        _ = recorder.write_text(json.dumps({"owner_staff_id": owner.id, "open_phases": open_phases}))
        _ = mapping.write_text(json.dumps({"identities": {source: identities[source]}}))
        with self.assertRaisesRegex(phase_reservation.StateRefused, "does not match reservation r2"):
            phase_reservation.bind_phase_handoff(owner, destination, "operation", handoff)
        _ = mapping.write_text(json.dumps({"identities": identities}))
        phase_reservation.bind_phase_handoff(owner, destination, "operation", handoff)
        phase_reservation.bind_phase_handoff(owner, destination, "operation", handoff)
        with self.assertRaisesRegex(phase_reservation.StateRefused, "another switch"):
            phase_reservation.bind_phase_handoff(owner, destination, "other-operation", handoff)
        successor = replace(owner, current_session=destination, ownership=staff.RecordedOwnership(2, "codex", "natedev"))
        keys = self.root / "keys"
        first = phase_reservation.phase_directory(self.session, "34h")
        environment = phase_reservation.retained_phase_environment(successor)
        self.assertEqual(environment[phase_reservation.SESSION_ENVIRONMENT], source)
        self.assertNotIn("CODEX_THREAD_ID", environment)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", environment)
        worker_id = staff.native_id(fixture_runtime_id("phase-handoff-worker"))
        worker = staff.StaffRow(worker_id, "test_worker", "i1716-gomez-3-worker", staff.ReportsTo(successor.id),
                                current_session=worker_id)
        live_worker = replace(worker, kind="worker", name="live-worker")
        record = staff.StaffSnapshot((successor, worker))
        with (mock.patch.object(staff, "local_snapshot", return_value=record),
              mock.patch.object(staff, "snapshot", return_value=record),
              mock.patch.dict(os.environ, {**environment, "CODEX_THREAD_ID": destination,
                                           "HELD_BERTH_KEY_LOG": str(keys)})):
            _ = recorder.write_text(json.dumps({"owner_staff_id": owner.id, "open_phases": [open_phases[0]]}))
            worker_environment = worker_panes.profile_worker_berth_environment(worker, record, self.session)
            self.assertEqual(worker_environment[phase_reservation.SESSION_ENVIRONMENT], source)
            self.assertEqual(worker_environment[berth_bound.BOUND_PHASE_ENVIRONMENT], "1")
            self.assertEqual(worker_panes.profile_worker_berth_environment(
                live_worker, staff.StaffSnapshot((successor, live_worker)), self.session),
                {"UNIT_RUN_DIR": str(self.session), phase_reservation.SESSION_ENVIRONMENT: source})
            name_file = first / work_name.WORK_NAME_FILE
            _ = name_file.write_text(phase_key)
            with self.assertRaisesRegex(phase_reservation.StateRefused, "does not match the verified bound key"):
                _ = phase_reservation.phase_session_for_owner(successor, self.session, "34h")
            with self.assertRaisesRegex(phase_reservation.StateRefused, "does not match the verified bound key"):
                _ = phase_reservation.phase_berth_session(self.session, destination, "34h")
            _ = name_file.write_text(source)
            _ = recorder.write_text(json.dumps({"owner_staff_id": owner.id, "open_phases": open_phases}))
            _ = (first / phase_reservation.FILES_FILE).write_text("src/one.py\n")
            _ = (second / phase_reservation.FILES_FILE).write_text("src/two.py\n")
            hook_path = Path(phase_reservation.__file__).resolve().parents[1] / "hooks" / "pre-tool-use-berth.py"
            decide = cast(Callable[[str], int], runpy.run_path(str(hook_path))["decide"])
            for tool, inputs, reservation in (
                ("apply_patch", {"command": "*** Update File: src/one.py\n"}, "r1"),
                ("Edit", {"file_path": str(self.repo / "src/two.py")}, "r2"),
            ):
                payload = json.dumps({"tool_name": tool, "tool_input": inputs,
                                      "cwd": str(self.repo), "session_id": destination})
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(decide(payload), 0)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(self.berth_calls()[-1][1:4], ["board", "--reservation", reservation])
            outside = self.root / "unconfigured"
            outside.mkdir()
            _ = subprocess.run(["git", "init", "-q", str(outside)], capture_output=True, check=True)
            payload = json.dumps({"tool_name": "apply_patch", "tool_input": {"command": "*** Update File: README\n"},
                                  "cwd": str(outside), "session_id": destination})
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(decide(payload), 0)
            self.assertEqual(output.getvalue(), "")
            earlier = ["release-checkpoint", "--phase", "34h", "--commit", self.checkpoint]
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(phase_reservation.main(earlier), 2)
            self.assertIn("reservation r1 of phase 34h stays held: its record names no checkpoint", errors.getvalue())
            self.assertEqual([shlex.split(part)[2] for part in errors.getvalue().split("`")[1::2]],
                             ["committed", "release-checkpoint"])
            phase_reservation.committed(first, self.checkpoint, repo=self.repo)
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(phase_reservation.main(earlier), 2)
            self.assertIn("reservation r1 of phase 34h stays active", errors.getvalue())
            command, = errors.getvalue().split("`")[1::2]
            self.assertEqual(shlex.split(command), ["python3", phase_reservation.__file__, *earlier])
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
                code = phase_reservation.main([*earlier, "--merged", "HEAD"])
                self.fail(f"release-checkpoint returned {code} with a merge override")
            self.assertEqual(refused.exception.code, 2)
            self.assertEqual(phase_reservation.read_state(first)["kind"], phase_reservation.PENDING)
            self.assertFalse(any(call[1:3] == ["release", "r1"] for call in self.berth_calls()))
            arguments = ["release-checkpoint", "--phase", "35", "--commit", later_checkpoint]
            for expected in ("released reservation r2", f"phase 35 was released before at checkpoint {later_checkpoint}"):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(phase_reservation.main(arguments), 0)
                self.assertEqual(output.getvalue(), expected + "\n")
            with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(phase_reservation.main(["release-checkpoint", "--phase", "36", "--commit", later_checkpoint]), 2)
            self.assertEqual((output.getvalue(), errors.getvalue()),
                             ("", "phase_reservation: phase 36 has no reservation record\n"))
            production = production_doc.ProductionDocument(self.repo / "production.md", "fixture", "main",
                self.repo, self.repo / "log.md", ZoneInfo("UTC")).for_owner(successor)
            unit = merge_checkpoint.Unit(owner.name, self.repo / "plan.md", self.repo, "fixture", owner.id)
            request = merge_checkpoint.MergeRequest(
                production=production, unit=unit, phase="34h", commit=self.checkpoint,
                kind=merge_checkpoint.CodeCheckpoint(), push=merge_checkpoint.GitPush(),
                promotion=production_doc.NoPromotion(), merge_tests=(), flakes=frozenset(), flaky_tests=frozenset(),
                units=(unit,), scratch=self.root, trailer=(), review_trial=merge_checkpoint.NoReviewTrial(),
                delivers="", cancel_prior=False, started="", regime="", holds=0, merge_defects=0, excluded="",
                staff_record=record)
            with (mock.patch.object(merge_checkpoint, "record"), mock.patch.object(merge_checkpoint, "end_phase_scratch"),
                  mock.patch.object(merge_checkpoint, "record_land"), contextlib.redirect_stdout(io.StringIO())):
                merge_checkpoint.finish_checkpoint(request, later_checkpoint, "fixture")
                merge_checkpoint.finish_checkpoint(request, later_checkpoint, "fixture")
            self.assertEqual((first / phase_reservation.RELEASED_FILE).read_text().strip(), self.checkpoint)
        self.assertEqual([json.loads(line) for line in keys.read_text().splitlines()], [["r2", phase_key], ["r1", source]])
        self.assertEqual(json.loads(mapping.read_text()), {"identities": identities})
        self.assertFalse(any(call[:2] == [str(self.repo), "check"] for call in self.berth_calls()))

    def test_live_unit_edits_and_makes_a_checkpoint_after_its_session_moves(self) -> None:
        """A live phase keeps its own reservation name, so a move of the session needs no binding."""
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        host = remote.local_machine()
        parent = fixture_member("showrunner", name="berth-parent")
        unit = fixture_member("unit", name="berth-director", parent=parent.id,
                              worktree=staff.PresentWorktree(host, self.repo))
        unit = staff.set_home(unit.id, staff.SessionHome(self.root / ".claude2"))
        self.session.mkdir(exist_ok=True)
        unit = staff.set_run(unit.id, staff.OpenRun(self.session))
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({
            "owner_staff_id": unit.id, "open_phases": [{"id": "34h", "instance_id": "fixture-34h", "status": "active"}]}))
        directory = phase_reservation.phase_directory(self.session, "34h")
        key = work_name.legacy_work_name(unit.current_session, "34h")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(key)
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.checkpoint + "\n")
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/one.py\n")
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({
            "identities": {key: {"reservation_id": "r1", "coordination_run_id": "c1"}}}))
        self.holders({"r1": self.repo})

        started = datetime.now(timezone.utc)
        destination = staff.native_id(fixture_runtime_id("berth-director-codex"))
        source = staff.record_switch_source(unit, "claude", host, started_at=started)
        self.assertIsNone(phase_reservation.capture_phase_handoff(source))
        moved = staff.publish_switch_owner(staff.fence_switch_owner(source), destination,
                                           staff.NativeOwnerStart("codex", host, started),
                                           home=staff.SessionHome(self.root / ".codex2"))
        moved = staff.end_live_switch(moved)
        self.assertEqual((moved.id, moved.current_session), (unit.id, destination))

        keys = self.root / "keys"
        hook = Path(phase_reservation.__file__).resolve().parents[1] / "hooks" / "pre-tool-use-berth.py"
        decide = cast(Callable[[str], int], runpy.run_path(str(hook))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "tool_input": {"command": "*** Update File: src/one.py\n"},
                              "cwd": str(self.repo), "session_id": destination})
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": destination, "HELD_BERTH_KEY_LOG": str(keys)}):
            for name in ("CLAUDE_CODE_SESSION_ID", "UNIT_RUN_DIR", berth_bound.BOUND_PHASE_ENVIRONMENT,
                         phase_reservation.SESSION_ENVIRONMENT):
                _ = os.environ.pop(name, None)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(decide(payload), 0)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(self.berth_calls()[-1][1:4], ["board", "--reservation", "r1"])
            checkpoint = self.commit("phase 34h checkpoint")
            code, _, errors = self.run_verb("committed", "--repo", str(self.repo), "--commit", checkpoint)
            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.PENDING)
            code, _, errors = self.run_verb("release", "--repo", str(self.repo), "--reservation", "r1")
            self.assertEqual((code, errors), (0, ""))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(phase_reservation.main(["release-checkpoint", "--phase", "34h", "--commit", checkpoint]), 0)
            self.assertEqual(output.getvalue(), "released reservation r1\n")
            self.assertEqual(phase_reservation.read_state(directory), {})
        self.assertEqual([json.loads(line) for line in keys.read_text().splitlines()], [["r1", key]])

    def test_profile_switch_retries_a_saved_berth_binding_before_releasing_work(self) -> None:
        from scripts.accounts import accounts, moves
        from scripts.agents import restart, stop_resume
        from scripts.accounts.test_role_map import set_fixture_test_route
        from scripts.agents.test_stop_resume import ProfileSwitchPeer, profile_switch_configuration
        from scripts.herdr import herdr, pane_launch
        from scripts.lib import models_registry

        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root)})))
        config = self.root / "switch-config"
        profile_switch_configuration().copy_to(config)
        staff_file = self.root / "staff.json"
        _ = self.enterContext(isolated_staff_file(staff_file, {
            "CONF_DIR": str(config), "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
        }))
        _ = self.enterContext(mock.patch.object(staff, "is_owner", return_value=True))
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": []}))
        set_fixture_test_route(self.root, claude="claude2")
        parent = fixture_member("test_showrunner", name="i1716-gomez-3-berth-parent")
        unit = fixture_unit_location(parent, "i1716-gomez-3-berth-director", self.repo)
        unit = staff.set_home(unit.id, staff.SessionHome(self.root / ".claude2"))
        unit = staff.publish_owner(unit, unit.current_session, "claude", "natedev",
                                   started_at=datetime.now().astimezone())
        unit = staff.set_run(unit.id, staff.OpenRun(self.session))
        directory = phase_reservation.phase_directory(self.session, "34h")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.checkpoint + "\n")
        later = phase_reservation.phase_directory(self.session, "35")
        later.mkdir()
        _ = (later / phase_reservation.STATE_FILE).write_text(json.dumps({"kind": phase_reservation.PENDING,
            phase_reservation.PENDING_FIELD: {"phase": "35", "reservation_id": "r2", "coordination_run_id": "c2",
                                              "phase_start_head": self.checkpoint, "checkpoint_commit": self.checkpoint}}))
        _ = (self.session / plan_history.STATE_FILENAME).write_text(json.dumps({
            "owner_staff_id": unit.id, "open_phases": [
                {"id": name, "instance_id": f"fixture-{name}", "status": "active"} for name in ("34h", "35")]}))
        key = work_name.legacy_work_name(unit.current_session, "34h")
        later_key = work_name.legacy_work_name(unit.current_session, "35")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(key)
        _ = (later / work_name.WORK_NAME_FILE).write_text(later_key)
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({
            "identities": {key: {"reservation_id": "r1", "coordination_run_id": "c1"},
                           later_key: {"reservation_id": "r2", "coordination_run_id": "c2"}}}))
        self.holders({"r1": self.repo, "r2": self.repo})
        destination = staff.native_id(fixture_runtime_id("phase-handoff-retry-destination"))
        account = accounts.CodexWorkersAccount("codex2", self.root / ".codex2")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        launch = restart.ProfileSwitchLaunch(unit, target, account, self.repo, "fixture", "test", {}, (),
                                              restart.DirectorSwitchAdmission())
        phases: list[str] = []
        peer = ProfileSwitchPeer(self.root)
        create_binding = atomic_file.create_text_atomic

        def bind_then_exit(path: Path, content: str) -> bool:
            wrote = create_binding(path, content)
            if wrote:
                phases.append("bind")
                raise SystemExit("Fixture exit after the Berth binding.")
            return wrote

        def stop_source(identity: str, family: str) -> stop_resume.Stopped:
            self.assertEqual((identity, family), (unit.current_session, "claude"))
            self.assertIsInstance(staff.resolve_owner(staff.local_snapshot(), unit.id), staff.OwnerFenced)
            phases.append("stop")
            return stop_resume.Stopped(identity, 123)

        def prove_destination(prepared: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                              started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertEqual(prepared.environment[phase_reservation.SESSION_ENVIRONMENT], unit.current_session)
            proof = restart.ProvedSwitchDestination(destination, pane, staff.NativeOwnerStart("codex", "natedev", started_at))
            peer.prove(unit.id, proof, prepared.home)
            return proof

        def accept_work(_prepared: restart.ProfileSwitchLaunch, owner: staff.StaffRow, _pane: str,
                        _source: staff.StaffRow, _family: staff.NativeFamily, _operation: str,
                        since: datetime, _client: herdr.Herdr) -> herdr.PromptSubmitted:
            self.assertEqual(owner.current_session, destination)
            self.assertEqual(phase_reservation.phase_session_for_owner(owner, self.session, "34h"), key)
            self.assertEqual(phase_reservation.phase_session_for_owner(owner, self.session, "35"), later_key)
            phases.append("accept")
            return herdr.PromptSubmitted(since)

        def switch() -> stop_resume.ProfileSwitchConfirmed | stop_resume.ProfileSwitchPending | stop_resume.ProfileSwitchRolledBack:
            return stop_resume.switch_profile(unit, staff.local_snapshot(), target, account.label, "a" * 32, "revision",
                original, publish_profile=lambda: None, verify_profile=lambda: None, restore_profile=lambda: None)

        with (peer.connected(), mock.patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"),
              mock.patch.object(accounts, "check_profile_switch_account", return_value=account),
              mock.patch.object(restart, "prepare_profile_switch", return_value=launch),
              mock.patch.object(restart, "profile_switch_pane", return_value="fixture:p1"),
              mock.patch.object(herdr.Herdr, "command_terminal", return_value="terminal-fixture:p1"),
              mock.patch.object(restart, "start_profile_destination", side_effect=prove_destination),
              mock.patch.object(restart, "resume_profile_work", side_effect=accept_work),
              mock.patch.object(phase_reservation, "create_text_atomic", side_effect=bind_then_exit),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              mock.patch.object(pane_launch, "staff_admitted"),
              mock.patch.object(stop_resume, "stop", side_effect=stop_source)):
            saved_run = self.session.rename(self.root / "saved run")
            result = switch()
            self.assertIsInstance(result, stop_resume.ProfileSwitchPending)
            assert isinstance(result, stop_resume.ProfileSwitchPending)
            self.assertIn("open run directory is missing", result.reason)
            self.assertEqual(phases, [])
            _ = saved_run.rename(self.session)
            with self.assertRaisesRegex(SystemExit, "Fixture exit after the Berth binding"):
                result = switch()
                self.fail(str(result))
            self.assertIsInstance(staff.resolve_owner(staff.local_snapshot(), unit.id), staff.OwnerFenced)
            result = switch()
            self.assertIsInstance(result, stop_resume.ProfileSwitchConfirmed, str(result))
            self.assertEqual(switch(), result)
        self.assertEqual(phases, ["stop", "bind", "accept"])
        self.assertEqual(peer.imports, [("a" * 32, unit.id)])

    def test_a_style_checkpoint_keeps_the_reservation_until_its_ticket_merge_releases_it(self) -> None:
        phase_dir = phase_reservation.phase_directory(self.session, "34h")
        with self.assertRaisesRegex(phase_reservation.StateRefused, "ticket names-1 needs the worktree"):
            phase_reservation.committed(phase_dir, self.checkpoint, "names-1")
        self.assertEqual(self.state(), ACTIVE)
        subfolder = self.repo / "src"
        subfolder.mkdir()
        self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint, "--ticket", "names-1", "--repo",
                                       str(subfolder))[0], 0)
        self.assertEqual(self.state(), {"kind": phase_reservation.PENDING, phase_reservation.PENDING_FIELD: {
            **cast(dict[str, object], ACTIVE["active_phase_reservation"]), "checkpoint_commit": self.checkpoint,
            "held_for_ticket": "names-1", "worktree": str(self.repo)}})
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.release(), (0, "phase 34h: released reservation r1\n", ""))
        self.assertIn([str(self.repo), "release", "r1", "--json"], self.berth_calls())
        self.assertEqual(self.state(), {})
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

    def test_committed_accepts_a_fix_after_refused_release(self) -> None:
        repo = ("--repo", str(self.repo))
        pending = (0, f"phase 34h: {phase_reservation.PENDING}\n", "")
        self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint, *repo), pending)
        self.board({"refuse": True})
        release = ["cargo-berth", "release", "r1", "--json"]
        refused = subprocess.run(release, cwd=self.repo, capture_output=True, check=False)
        self.assertEqual(refused.returncode, 6)

        fix = self.commit("Fix the release failure")
        self.assertEqual(self.run_verb("committed", "--commit", fix, *repo), pending)
        self.assertEqual(self.state()[phase_reservation.PENDING_FIELD], {
            **cast(dict[str, object], ACTIVE["active_phase_reservation"]), "checkpoint_commit": fix})
        self.board({})
        _ = subprocess.run(release, cwd=self.repo, capture_output=True, check=True)
        self.assertEqual(self.run_verb("clear", "--released", fix, *repo), (0, "phase 34h: cleared\n", ""))
        phase_dir = phase_reservation.phase_directory(self.session, "34h")
        self.assertEqual((phase_dir / phase_reservation.RELEASED_FILE).read_text(), fix + "\n")
        self.assertEqual(self.state(), {})

    def test_committed_refuses_a_fix_without_the_pending_checkpoint(self) -> None:
        repo = ("--repo", str(self.repo))
        self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint, *repo)[0], 0)
        pending = self.state()
        unrelated = self.commit_tree("Another branch")
        code, _, errors = self.run_verb("committed", "--commit", unrelated, *repo)
        self.assertEqual(code, 2)
        self.assertIn(f"the phase is {phase_reservation.PENDING}, not active", errors)
        self.assertEqual(self.state(), pending)

    def test_committed_needs_no_step_when_the_record_names_a_later_checkpoint(self) -> None:
        repo = ("--repo", str(self.repo))
        later = self.commit("Later checkpoint")
        self.assertEqual(self.run_verb("committed", "--commit", later, *repo)[0], 0)
        before = self.state()
        for status, tip in (("active", ""), ("outstanding", later)):
            with self.subTest(status=status):
                self.board({"r1": {"status": status, "protected_tip": tip}})
                code, _, errors = self.run_verb("committed", "--commit", self.checkpoint, *repo)
                self.assertEqual(code, 2)
                self.assertIn(f"the record already names the later checkpoint {later}, which contains {self.checkpoint}. "
                              + "No step is needed.", errors)
                self.assertNotIn("`", errors)
                self.assertEqual(self.state(), before)

    def test_a_failed_berth_read_gives_the_reason_of_berth(self) -> None:
        with mock.patch.object(phase_reservation, "_berth", return_value={"message": "ledger busy"}):
            with self.assertRaisesRegex(phase_reservation.StateRefused, "Berth cannot read reservation r1: ledger busy"):
                _ = phase_reservation._lifecycle(self.repo, "r1")  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(phase_reservation.lifecycle(self.repo, "r1"), "")
        unknown = {"message": "unknown reservation", "payload": {"data": {
            "reservation_id": "r1", "status": "unknown_reservation"}}}
        with mock.patch.object(phase_reservation, "_berth", return_value=unknown):
            self.assertEqual(phase_reservation._lifecycle(self.repo, "r1"), {})  # pyright: ignore[reportPrivateUsage]

    def test_committed_accepts_another_commit_only_when_berth_holds_the_reservation_there(self) -> None:
        repo = ("--repo", str(self.repo))
        pending = (0, f"phase 34h: {phase_reservation.PENDING}\n", "")
        self.assertEqual(self.run_verb("committed", "--commit", self.checkpoint, *repo), pending)
        before = self.state()
        other = self.commit_tree("The same work on main")
        for status, tip, next_step in (("active", "", True), ("outstanding", self.checkpoint, True),
                                       ("released_after_checkpoint", self.checkpoint, False),
                                       ("released_without_checkpoint", "", False)):
            with self.subTest(refused=status):
                self.board({"r1": {"status": status, "protected_tip": tip}})
                code, _, errors = self.run_verb("committed", "--commit", other, *repo)
                self.assertEqual(code, 2)
                self.assertIn(f"the phase is {phase_reservation.PENDING}, not active", errors)
                self.assertEqual(self.state(), before)
                commands = [shlex.split(part) for part in errors.split("`")[1::2]]
                self.assertEqual([(command[2], command[-2:]) for command in commands], [
                    ("release", ["--reservation", "r1"]), ("committed", ["--commit", other])] if next_step else [])
        for status in ("outstanding", "released_after_checkpoint"):
            with self.subTest(accepted=status):
                phase_reservation._write_state(phase_reservation.phase_directory(self.session, "34h"), before)  # pyright: ignore[reportPrivateUsage]
                self.board({"r1": {"status": status, "protected_tip": other}})
                self.assertEqual(self.run_verb("committed", "--commit", other, *repo), pending)
                self.assertEqual(self.state()[phase_reservation.PENDING_FIELD], {
                    **cast(dict[str, object], ACTIVE["active_phase_reservation"]), "checkpoint_commit": other})
        self.assertEqual(self.run_verb("clear", "--released", other, *repo), (0, "phase 34h: cleared\n", ""))

    def test_committed_keeps_a_ticket_record_when_berth_holds_another_commit(self) -> None:
        self.hold()
        before = self.state()
        other = self.commit_tree("The same work on main")
        self.board({"r1": {"status": "outstanding", "protected_tip": other}})
        code, _, errors = self.run_verb("committed", "--commit", other, "--repo", str(self.repo))
        self.assertEqual(code, 2)
        self.assertTrue(errors.endswith(f"the phase is {phase_reservation.PENDING}, not active\n"), errors)
        self.assertEqual(self.state(), before)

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

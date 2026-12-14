"""The Codex berth hook and its checkpoint backstop, against a fake cargo-berth and temp repos."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
from dataclasses import replace
import os
import runpy
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from collections.abc import Callable
from typing import cast, override
from unittest import mock

from scripts.berth import work_name
from scripts.direct import phase_reservation  # noqa: E402
from scripts.direct.test_phase_reservation import isolate_fixture_git, make_fixture_worktree, model_worktree_environment
from scripts.astra import design_roles  # noqa: E402
from scripts.production import staff  # noqa: E402
from scripts.agents import member_launch  # noqa: E402
from scripts.astra import astra_work  # noqa: E402
from scripts.production.staff_test_support import (  # noqa: E402
    fixture_runtime_id, fixture_worker, fixture_unit_location, isolated_staff_file, showrunner_relationship, unit_membership,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

HOOK = Path(__file__).with_name("pre-tool-use-berth.py")
SHELL_HOOK = Path(__file__).with_name("post-tool-use-berth.py")
DIRECTOR = fixture_runtime_id("sid-director")
RESERVATION = "01a13f9c-0000-7000-8000-000000000001"
RUN = "01a13f9c-0000-7000-8000-0000000000aa"
HEAD = "0123456789abcdef0123456789abcdef01234567"
FAKE_BERTH = r'''#!__PYTHON__
import json, os, sys
with open(os.environ["FAKE_BERTH_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                          "session": os.environ.get("CARGO_BERTH_SESSION_ID")}) + "\n")
board = os.environ["FAKE_BERTH_ANSWER"] + ".board"
with open(board if sys.argv[1] == "board" and os.path.exists(board) else os.environ["FAKE_BERTH_ANSWER"]) as source:
    answer = json.load(source)
if sys.argv[1] == "claim" and answer["status"] == "clear":
    data = answer["payload"]["data"]["acquisition"]
    data["session_mapping_publication"] = {"status": "published"}
    answer = {"status": "claimed", "payload": {"kind": "claim", "data": data}}
print(json.dumps(answer))
'''
AWAITING: dict[str, object] = {"kind": "enrolled_awaiting_first_touch", "phase": "15"}
EARLIER = "01a15ec6-0000-7000-8000-000000000001"
ACTIVE_EARLIER: dict[str, object] = {"kind": "active", "active_phase_reservation": {
    "reservation_id": EARLIER, "coordination_run_id": RUN, "phase": "15", "phase_start_head": "f" * 40}}


def envelope(status: str, message: str = "", acquisition: dict[str, str] | None = None) -> dict[str, object]:
    data: dict[str, object] = {"acquisition": acquisition} if acquisition else {}
    return {"verb": "check", "status": status, "message": message, "payload": {"kind": "check", "data": data}}


def acquired(reservation: str = RESERVATION) -> dict[str, str]:
    return {"kind": "appended", "reservation_id": reservation, "coordination_run_id": RUN, "phase_start_head": HEAD}


def patch_text(*headers: str) -> str:
    return "\n".join(["*** Begin Patch", *headers, "+line", "*** End Patch"])


class BerthHookTests(unittest.TestCase):
    root: Path = Path()
    main: Path = Path()
    repo: Path = Path()
    session_dir: Path = Path()
    bin_dir: Path = Path()
    environment: dict[str, str] = {}
    held_head: str = ""
    owner_id: staff.StaffId = staff.StaffId(fixture_runtime_id("berth-unit"))

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, self.root)
        self.main = self.root / "rust" / "fixture"
        (self.main / "src").mkdir(parents=True)
        for command in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"],
                        ["config", "gc.auto", "0"], ["config", "maintenance.auto", "false"]):
            _ = subprocess.run(["git", "-C", str(self.main), *command], check=True, capture_output=True)
        _ = (self.main / "src" / "lib.rs").write_text("fn a() {}\n")
        _ = subprocess.run(["git", "-C", str(self.main), "add", "-A"], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(self.main), "commit", "-q", "-m", "base"], check=True, capture_output=True)
        self.session_dir = self.root / "unit" / "run-1"
        self.session_dir.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        fake = self.bin_dir / "cargo-berth"
        _ = fake.write_text(FAKE_BERTH.replace("__PYTHON__", sys.executable))
        fake.chmod(0o755)
        self.environment = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "CLAUDE_CODE_SESSION_ID": DIRECTOR,
            "STAFF_FILE": str(self.root / "unit" / "staff.json"),
            "FAKE_BERTH_LOG": str(self.root / "berth.log"),
            "FAKE_BERTH_ANSWER": str(self.root / "answer.json"),
            "DESIGN_ROLES_STATE": str(self.root / "design-roles"),
            "DESIGN_OWNERSHIP_STATE": str(self.root / "design-ownership"),
            "DESIGN_ROLES_HOST": "fixture-host",
            **model_worktree_environment(self.root, self.root / "config"),
            "HERDR_BIN": MISSING_HERDR_BIN,
        }
        with mock.patch.dict(os.environ, self.environment, clear=True):
            self.repo = make_fixture_worktree(self.main, "design-unit", "home")
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", self.environment))
        production = self.main / "production.md"
        _ = production.write_text("# Demo fixture\n")
        parent = staff.set_doc(showrunner_relationship("demo").id, staff.LiveDoc("natedev", production))
        owner = fixture_unit_location(parent, "design-unit", self.repo)
        owner = staff.update_current_session(owner.id, staff.native_id(DIRECTOR))
        _ = staff.set_run(owner.id, staff.OpenRun(self.session_dir))
        self.owner_id = owner.id
        self.recorder_phases("15")
        _ = self.environment.pop("CARGO_BERTH_SESSION_ID", None)
        # A test run from inside a seat inherits its run; each test names the run it wants.
        _ = self.environment.pop("UNIT_RUN_DIR", None)
        self.answer(envelope("clear", acquisition=acquired()))
        _ = self.state(AWAITING)

    def answer(self, value: dict[str, object]) -> None:
        _ = (self.root / "answer.json").write_text(json.dumps(value))

    def state(self, value: dict[str, object] | None = None, phase: str = "15") -> dict[str, object]:
        directory = phase_reservation.phase_directory(self.session_dir, phase)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / phase_reservation.STATE_FILE
        if value is not None:
            _ = path.write_text(json.dumps(value))
            _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR, phase))
        return cast(dict[str, object], json.loads(path.read_text()))

    def open_second_phase(self) -> None:
        """Phase 16 opens beside 15; each lists its files."""
        _ = self.state({"kind": "enrolled_awaiting_first_touch", "phase": "16"}, phase="16")
        self.recorder_phases("15", "16")
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.FILES_FILE).write_text(
            "src/lib.rs\n")
        _ = (phase_reservation.phase_directory(self.session_dir, "16") / phase_reservation.FILES_FILE).write_text(
            "./src/panels/\ndocs/panels.md\n")

    def make_phase_worktree(self, phase: str) -> Path:
        with mock.patch.dict(os.environ, self.environment, clear=True):
            return make_fixture_worktree(self.main, "design-unit", f"p{phase}")

    def claim_phase_worktree(self, phase: str, root: Path) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, phase)
        state = directory / phase_reservation.STATE_FILE
        before = state.read_bytes()
        state.unlink()
        try:
            with mock.patch.dict(os.environ, self.environment, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
                code = phase_reservation.main(["claim", "--session-dir", str(self.session_dir),
                                               "--phase", phase, "--repo", str(root)])
            self.assertEqual(code, 0, errors.getvalue())
        finally:
            _ = state.write_bytes(before)

    def berth_calls(self) -> list[dict[str, object]]:
        log = self.root / "berth.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [cast(dict[str, object], json.loads(line)) for line in lines]

    def test_document_job_checks_the_plan_before_requesting_a_berth(self) -> None:
        repo = self.repo.resolve()
        allowed = repo / "plan.md"
        folder = self.root / "fresh-job"
        brief = astra_work.DocumentBrief("i1716-berth-5a-caller", "edit-plan", "designer", "", str(repo),
                                        "Edit the plan.", (), (str(allowed),))
        profile = astra_work.JobProfile("codex", "gpt-test", "high", "", "codex1")
        _ = astra_work.reserve_document_job(folder, brief, profile)
        self.environment[member_launch.DOCUMENT_JOB_ENV] = str(folder)
        accepted = self.hook("*** Begin Patch\n*** Add File: plan.md\n+# Plan\n*** End Patch", cwd=repo)
        self.assertEqual((accepted.returncode, accepted.stdout, accepted.stderr), (0, "", ""))
        refused = self.hook("*** Begin Patch\n*** Add File: outside.md\n+# Outside\n*** End Patch", cwd=repo)
        self.assertEqual(refused.returncode, 0, refused.stderr)
        self.assertIn("outside the named plan paths", refused.stdout)
        self.assertEqual(self.berth_calls(), [])

    def hook(self, patch: str, tool: str = "apply_patch", cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        payload = {"tool_name": tool, "cwd": str(cwd or self.repo), "tool_input": {"command": patch}}
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True,
                              text=True, check=False, env=self.environment, timeout=TEST_HANG_GUARD_SECS)

    def bind_designer(self, directory: Path, phase: str) -> None:
        design_id = "00000000-0000-4000-8000-000000000036"
        binding = design_roles.DesignBoundToPhase(str(directory), phase, str(self.repo), ("src/lib.rs",))
        parent = unit_membership("demo", "design-unit")
        parent = staff.set_worktree(parent.id, staff.PresentWorktree("natedev", self.repo), expected=parent.worktree)
        binding = replace(binding, checkout=design_roles.UnitCheckout(parent.id))
        thread = fixture_runtime_id("berth-designer")
        worker = fixture_worker("lasting-designer", parent.id, runtime_id=thread)
        design = design_roles.HeldDesign(design_roles.DesignPlacement(design_id, "fixture-host", 2), "fixture-repo",
                                  str(self.repo), str(self.repo / "design.md"), "design",
                                  "2026-10-21T12:00:00+00:00", binding,
                                  (design_roles.RoleInstance("designer", "lasting-designer", design_roles.RoleOpen(worker.id)),
                                   design_roles.RoleInstance("reviewer", "lasting-reviewer", design_roles.RoleNotOpened())),
                                  checkout=design_roles.UnitCheckout(parent.id))
        self.environment.update({"HELD_DESIGN_ID": design_id, "DESIGN_BINDING_GENERATION": "2"})
        with mock.patch.dict(os.environ, self.environment):
            design_roles._save(design)  # pyright: ignore[reportPrivateUsage]
        _ = (directory / "phases" / phase / "files").write_text("src/lib.rs\n")
        _ = (directory / "progress_history_state.json").write_text(json.dumps({
            "run_id": directory.name, "owner_staff_id": parent.id, "history_file": str(self.root / (directory.name + ".jsonl")),
            "open_phases": [{"id": phase, "instance_id": "instance-" + phase, "status": "active"}],
        }))

    def held_hook(self, patch: str) -> str:
        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {"command": patch}})
        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(staff, "runtime_id", return_value=DIRECTOR), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(decide(payload), 0)
        return output.getvalue()

    def test_held_designer_uses_rebound_run_while_old_board_folder_still_exists(self) -> None:
        current = self.side_run()
        self.bind_designer(current, "7")
        self.environment["UNIT_RUN_DIR"] = str(self.session_dir)
        self.assertEqual(self.held_hook(patch_text("*** Update File: src/lib.rs")), "")
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "7")])
        self.assertEqual(self.state(), AWAITING)
        state = cast(dict[str, object], json.loads((current / "phases/7" / phase_reservation.STATE_FILE).read_text()))
        self.assertEqual(state["kind"], "active")

    def test_held_patch_rejects_stale_generation_and_both_unlisted_rename_paths_before_attribution(self) -> None:
        self.bind_designer(self.session_dir, "15")
        cases = (
            ("1", patch_text("*** Update File: src/lib.rs")),
            ("2", patch_text("*** Update File: src/lib.rs", "*** Move to: src/other.rs")),
            ("2", patch_text("*** Update File: src/other.rs", "*** Move to: src/lib.rs")),
            ("2", patch_text("*** Update File: src/lib.rs", "*** Add File: private.md")),
        )
        for generation, command in cases:
            with self.subTest(generation=generation, patch=command):
                self.environment["DESIGN_BINDING_GENERATION"] = generation
                refused = cast(dict[str, object], json.loads(self.held_hook(command)))
                self.assertEqual(cast(dict[str, object], refused["hookSpecificOutput"])["permissionDecision"], "deny")
                self.assertEqual(self.berth_calls(), [])
                self.assertEqual(self.state(), AWAITING)

    def test_held_designer_fails_closed_when_the_engine_cannot_read_its_ledger(self) -> None:
        self.bind_designer(self.session_dir, "15")
        self.answer(envelope("ledger_unreadable"))
        refused = cast(dict[str, object], json.loads(self.held_hook(patch_text("*** Update File: src/lib.rs"))))
        detail = cast(dict[str, object], refused["hookSpecificOutput"])
        self.assertEqual(detail["permissionDecision"], "deny")
        self.assertIn("ledger", str(detail["permissionDecisionReason"]))
        self.assertEqual(self.state(), AWAITING)

    def test_a_path_a_sibling_phase_holds_allows_the_edit_and_records_nothing(self) -> None:
        # The engine names the sibling's reservation and leaves this phase's session unmapped.
        answer = envelope("clear", acquisition=acquired())
        data = cast(dict[str, object], cast(dict[str, object], answer["payload"])["data"])
        cast(dict[str, object], data["acquisition"])["session_mapping_publication"] = {"status": "left_unmapped"}
        self.answer(answer)
        before = self.state()
        result = self.hook(patch_text("*** Update File: lib.rs"), cwd=self.repo / "src")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state(), before)

    def answer_left_unmapped(self) -> None:
        """The engine names a reservation another session of the run holds, and leaves the phase's unmapped."""
        answer = envelope("clear", acquisition=acquired())
        data = cast(dict[str, object], cast(dict[str, object], answer["payload"])["data"])
        cast(dict[str, object], data["acquisition"])["session_mapping_publication"] = {"status": "left_unmapped"}
        self.answer(answer)

    def map_director_session(self, reservation: str = RESERVATION) -> None:
        """cargo-berth's session map names `reservation` for the director's bare session id."""
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            DIRECTOR: {"coordination_run_id": RUN, "reservation_id": reservation}}}))

    def test_with_one_open_phase_the_directors_own_reservation_is_recorded_active(self) -> None:
        # The director edited the plan doc itself, so its reservation is mapped to the bare session id.
        self.answer_left_unmapped()
        self.map_director_session()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)

    def test_the_hook_records_the_directors_own_reservation_with_one_open_phase(self) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        result = self.hook(patch_text("*** Update File: lib.rs"), cwd=self.repo / "src")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state()["kind"], "active")

    def test_a_left_unmapped_reservation_needs_the_directors_mapping_not_a_single_open_phase(self) -> None:
        self.answer_left_unmapped()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for case in ("another reservation mapped", "a sibling phase open"):
            with self.subTest(case=case):
                if case == "another reservation mapped":
                    self.map_director_session(reservation="01a13f9c-0000-7000-8000-000000000002")
                else:
                    shutil.rmtree(self.main / ".git" / phase_reservation.LEDGER_DIRECTORY)
                    self.map_director_session()
                    self.open_second_phase()
                code, written = self.backstop()
                self.assertEqual(code, 0)
                if case == "another reservation mapped":
                    self.assertIn(f"the reservation is not mapped to a session: {RESERVATION}", written)
                    self.assertEqual(self.state(), AWAITING)
                else:
                    self.assertIn(f"Active, reservation {RESERVATION}", written)
                    self.assertEqual(self.state()["active_phase_reservation"], {
                        "reservation_id": RESERVATION, "coordination_run_id": RUN,
                        "phase": "15", "phase_start_head": HEAD})
                    self.assertEqual(self.state(phase="16"), {
                        "kind": "enrolled_awaiting_first_touch", "phase": "16"})

    def test_a_siblings_active_reservation_is_not_recorded_from_the_directors_mapping(self) -> None:
        self.assert_sibling_reservation_stays_unrecorded(phase_reservation.ACTIVE)

    def test_a_siblings_pending_release_is_not_recorded_from_the_directors_mapping(self) -> None:
        self.assert_sibling_reservation_stays_unrecorded(phase_reservation.PENDING)

    def test_a_siblings_mapped_reservation_is_not_recorded_from_the_directors_mapping(self) -> None:
        self.assert_sibling_reservation_stays_unrecorded("mapped")

    def test_the_directors_mapping_must_name_the_acquired_run(self) -> None:
        self.answer_left_unmapped()
        self.open_second_phase()
        self.map_director_session()
        path = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
        _ = path.write_text(json.dumps({"identities": {
            DIRECTOR: {"reservation_id": RESERVATION, "coordination_run_id": "another-run"}}}))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"the reservation is not mapped to a session: {RESERVATION}", written)
        self.assertEqual(self.state(), AWAITING)

    def test_a_siblings_different_reservation_does_not_block_the_directors_reservation(self) -> None:
        self.answer_left_unmapped()
        self.open_second_phase()
        self.map_director_session()
        sibling = self.state({"kind": phase_reservation.ACTIVE, "active_phase_reservation": {
            "reservation_id": EARLIER, "coordination_run_id": RUN,
            "phase": "16", "phase_start_head": HEAD}}, phase="16")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual(self.state()["kind"], phase_reservation.ACTIVE)
        self.assertEqual(self.state(phase="16"), sibling)

    def assert_sibling_reservation_stays_unrecorded(self, holding: str) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        self.open_second_phase()
        if holding == "mapped":
            path = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
            _ = path.write_text(json.dumps({"identities": {
                DIRECTOR: {"reservation_id": RESERVATION, "coordination_run_id": RUN},
                work_name.legacy_work_name(DIRECTOR, "16"): {
                    "reservation_id": RESERVATION, "coordination_run_id": RUN}}}))
        else:
            field = "active_phase_reservation" if holding == phase_reservation.ACTIVE else phase_reservation.PENDING_FIELD
            _ = self.state({"kind": holding, field: {
                "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "16",
                "phase_start_head": HEAD, "checkpoint_commit": "b" * 40}}, phase="16")
        sibling_before = self.state(phase="16")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn("a sibling phase's reservation holds every changed path", written)
        self.assertEqual(self.state(), AWAITING)
        self.assertEqual(self.state(phase="16"), sibling_before)

    def test_the_hook_records_the_directors_reservation_when_the_sibling_holds_nothing(self) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        self.open_second_phase()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state()["active_phase_reservation"], {
            "reservation_id": RESERVATION, "coordination_run_id": RUN,
            "phase": "15", "phase_start_head": HEAD})
        self.assertEqual(self.state(phase="16"), {"kind": "enrolled_awaiting_first_touch", "phase": "16"})

    def test_claim_records_the_directors_reservation_when_the_sibling_holds_nothing(self) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        self.open_second_phase()
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output):
            code = phase_reservation.main(["claim", "--session-dir", str(self.session_dir), "--phase", "15",
                                           "--repo", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", output.getvalue())
        self.assertEqual(self.state()["kind"], phase_reservation.ACTIVE)
        self.assertEqual(self.state(phase="16"), {"kind": "enrolled_awaiting_first_touch", "phase": "16"})

    def test_a_seat_first_touch_checks_its_paths_and_records_active(self) -> None:
        result = self.hook(patch_text("*** Add File: new.rs", "*** Update File: lib.rs"), cwd=self.repo / "src")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [{"argv": ["check", "src/new.rs", "src/lib.rs", "--json"],
                                               "cwd": str(self.repo), "session": work_name.legacy_work_name(DIRECTOR, "15")}])
        self.assertEqual(self.state(), {"kind": "active", "active_phase_reservation": {
            "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15", "phase_start_head": HEAD,
        }})

    def side_run(self) -> Path:
        """A second run of the same director, its phase 7 open; the marker still names run-1."""
        run = self.root / "unit" / "run-2"
        directory = phase_reservation.phase_directory(run, "7")
        directory.mkdir(parents=True)
        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(
            {"kind": "enrolled_awaiting_first_touch", "phase": "7"}))
        _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR, "7"))
        _ = (run / "progress_history_state.json").write_text(json.dumps({
            "owner_staff_id": self.owner_id, "open_phases": [{"id": "7", "status": "active"}]}))
        return run

    def test_a_seat_of_a_side_run_checks_its_own_runs_phase_not_the_markers(self) -> None:
        run = self.side_run()
        self.environment["UNIT_RUN_DIR"] = str(run)
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "7")])
        state_path = phase_reservation.phase_directory(run, "7") / phase_reservation.STATE_FILE
        self.assertEqual(cast(dict[str, object], json.loads(state_path.read_text()))["kind"], "active")
        self.assertEqual(self.state(), AWAITING)

    def test_without_a_board_dir_the_marker_names_the_run(self) -> None:
        _ = self.side_run()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "15")])
        self.assertEqual(self.state()["kind"], "active")

    def test_a_board_dir_that_is_gone_falls_back_to_the_marker(self) -> None:
        _ = self.side_run()
        self.environment["UNIT_RUN_DIR"] = str(self.root / "unit" / "ended-run")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "15")])
        self.assertEqual(self.state()["kind"], "active")

    def test_an_active_phase_keeps_the_reservation_its_check_still_names(self) -> None:
        _ = self.state(ACTIVE_EARLIER | {"active_phase_reservation": {
            "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15", "phase_start_head": HEAD}})
        before = self.state()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(len(self.berth_calls()), 1)
        self.assertEqual(self.state(), before)

    def test_an_active_phase_follows_a_new_reservation_after_berth_released_its_own(self) -> None:
        """cargo-liner handler-unit phase 22: berth released 01a15ec6 at a shrink checkpoint, the next
        seat edit acquired 01a15ec8, and the record still named 01a15ec6, so drift exited 5."""
        _ = self.state(ACTIVE_EARLIER)
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"]),
                         {"reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15",
                          "phase_start_head": HEAD})

    def test_a_blocked_check_refuses_the_edit_with_the_engine_reason(self) -> None:
        message = "src/lib.rs is held by reservation 01a1 of run hana"
        for punctuation in ("", "."):
            with self.subTest(punctuation=punctuation):
                self.answer(envelope("blocked_by_overlap", message + punctuation))
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual(result.returncode, 0, result.stderr)
                output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                self.assertEqual((output["hookEventName"], output["permissionDecision"]), ("PreToolUse", "deny"))
                self.assertIn(f"blocked_by_overlap: {message}. Do not retry", output["permissionDecisionReason"])
                self.assertEqual(self.state(), AWAITING)

    def test_an_unenrolled_repository_is_allowed_silently(self) -> None:
        self.answer(envelope("unconfigured", "this repository has no cargo-berth configuration"))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state(), AWAITING)

    def test_an_unreadable_ledger_allows_the_edit_as_the_engine_does(self) -> None:
        # A scratch clone carries the berth configuration but no ledger (hana, 2026-10-20).
        self.answer(envelope("ledger_unreadable", "cargo-berth could not establish edit safety; "
                             + "editing is allowed because ledger loss fails open."))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state(), AWAITING)

    def test_a_codex_session_that_is_no_seat_is_never_checked(self) -> None:
        self.environment["CLAUDE_CODE_SESSION_ID"] = "sid-not-a-unit"
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [])

    def test_other_tools_and_paths_outside_the_repository_are_not_checked(self) -> None:
        self.assertEqual(self.hook(patch_text("*** Update File: src/lib.rs"), tool="shell").stdout, "")
        outside = self.hook(patch_text(f"*** Add File: {self.root / 'scratch' / 'notes.md'}"))
        self.assertEqual((outside.returncode, outside.stdout), (0, ""), outside.stderr)
        self.assertEqual(self.berth_calls(), [])

    def shell_hook(self, cwd: Path | None = None, remote: bool = False) -> subprocess.CompletedProcess[str]:
        # Every required field of Codex 0.177's post-tool-use.command.input schema, for a shell command.
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(cwd or self.repo),
                   "session_id": "codex-thread-1", "model": "gpt-test", "permission_mode": "bypassPermissions",
                   "tool_input": {"command": "python3 - <<'EOF'"}, "tool_response": {"exit_code": 0},
                   "tool_use_id": "call-1", "transcript_path": None, "turn_id": "turn-1",
                   "tool_target_is_remote": remote}
        return subprocess.run([sys.executable, str(SHELL_HOOK)], input=json.dumps(payload), capture_output=True,
                              text=True, check=False, env=self.environment, timeout=TEST_HANG_GUARD_SECS)

    def test_a_shell_command_that_changed_no_file_asks_no_berth(self) -> None:
        result = self.shell_hook()
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state(), AWAITING)

    def test_a_shell_write_claims_its_changed_paths_once(self) -> None:
        # List 2783: a Codex writer edited source through a python heredoc, and berth saw no path.
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        _ = (self.repo / "src" / "new.rs").write_text("fn c() {}\n")
        result = self.shell_hook(cwd=self.repo / "src")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [{"argv": ["check", "src/lib.rs", "src/new.rs", "--json"],
                                               "cwd": str(self.repo),
                                               "session": work_name.legacy_work_name(DIRECTOR, "15")}])
        self.assertEqual(self.state()["kind"], "active")
        again = self.shell_hook()
        self.assertEqual((again.returncode, again.stdout), (0, ""), again.stderr)
        self.assertEqual(len(self.berth_calls()), 1)
        (self.repo / "src" / "lib.rs").unlink()
        deleted = self.shell_hook()
        self.assertEqual((deleted.returncode, deleted.stdout), (0, ""), deleted.stderr)
        self.assertEqual(len(self.berth_calls()), 1)

    def test_a_shell_write_without_open_work_claims_under_a_saved_name(self) -> None:
        self.recorder_phases()
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        (directory / phase_reservation.STATE_FILE).unlink()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        result = self.shell_hook()
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()

    def test_a_shell_write_of_a_held_path_stops_the_worker_at_each_command(self) -> None:
        self.answer(envelope("blocked_by_overlap", "src/lib.rs is held by reservation 01a1 of run hana"))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                result = self.shell_hook()
                self.assertEqual(result.returncode, 0, result.stderr)
                output = cast(dict[str, object], json.loads(result.stdout))
                self.assertEqual((output["continue"], output["decision"]), (False, "block"))
                self.assertIn("blocked_by_overlap: src/lib.rs is held by reservation 01a1 of run hana.",
                              str(output["stopReason"]))
                self.assertEqual(len(self.berth_calls()), attempt)
        self.assertEqual(self.state(), AWAITING)

    def test_a_shell_write_meets_the_fail_open_answers_of_the_edit_hook(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        # The edit hook asks each time; the shell hook asks again only after an unread ledger.
        for status, calls in (("ledger_unreadable", 2), ("ledger_unreadable", 4), ("unconfigured", 6), ("unconfigured", 7)):
            with self.subTest(status=status, calls=calls):
                self.answer(envelope(status, "fixture answer"))
                edit = self.hook(patch_text("*** Update File: src/lib.rs"))
                result = self.shell_hook()
                self.assertEqual((edit.stdout, result.returncode, result.stdout), ("", 0, ""), result.stderr)
                self.assertEqual(len(self.berth_calls()), calls)
        self.assertEqual(self.state(), AWAITING)

    def test_a_shell_command_outside_a_unit_a_repository_or_this_filesystem_asks_no_berth(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        outside = self.root / "scratch"
        outside.mkdir()
        self.assertEqual(self.shell_hook(cwd=outside).stdout, "")
        self.assertEqual(self.shell_hook(remote=True).stdout, "")
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        self.assertEqual(self.shell_hook().stdout, "")
        self.assertEqual(self.berth_calls(), [])

    def test_a_missing_engine_refuses_the_edit(self) -> None:
        git_only = self.root / "git-only"
        git_only.mkdir()
        git = shutil.which("git")
        assert git is not None
        (git_only / "git").symlink_to(git)
        self.environment["PATH"] = str(git_only)
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("not_installed: the cargo-berth binary is not on PATH.", output["permissionDecisionReason"])

    def recorder_phases(self, *phases: str) -> None:
        records = [{"id": phase, "status": "active"} for phase in phases]
        _ = (self.session_dir / "progress_history_state.json").write_text(json.dumps({
            "owner_staff_id": self.owner_id,
            "open_phases": records}))

    def map_phase_session(self, phase: str) -> None:
        """Berth's session map names the phase's own session, as a check acquired under it leaves it."""
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir(exist_ok=True)
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            work_name.legacy_work_name(DIRECTOR, phase): {"reservation_id": RESERVATION,
                                                                   "coordination_run_id": RUN}}}))

    def hold_phase(self) -> None:
        """Phase 15's own session maps to a reservation the board shows active, with the phase baseline written."""
        self.map_phase_session("15")
        self.board("active", reservation=RESERVATION)
        self.held_head = phase_reservation.commit_id(self.repo, "HEAD")
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.BASELINE_FILE).write_text(
            self.held_head + "\n")

    def assert_held_without_a_check(self) -> None:
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["board", "--reservation", RESERVATION, "--json"]])
        self.assertEqual(self.state()["active_phase_reservation"], {
            "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15", "phase_start_head": self.held_head})

    def test_an_edit_in_a_phase_that_holds_its_reservation_runs_no_berth_check(self) -> None:
        # The check took 77 s on 2026-10-29; Codex stops this hook at 30 s and refused the edit.
        self.hold_phase()
        self.answer(envelope("timed_out", "cargo-berth check did not answer"))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_held_without_a_check()

    def test_a_live_reservation_checks_a_file_outside_its_exact_claim(self) -> None:
        self.environment["HOME"] = str(self.root)
        self.hold_phase()
        self.answer(envelope("blocked", "a peer holds src/new.rs"))
        result = self.hook(patch_text("*** Add File: src/new.rs"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a peer holds src/new.rs", result.stdout)
        self.assertEqual([call["argv"] for call in self.berth_calls()], [
            ["board", "--reservation", RESERVATION, "--json"], ["check", "src/new.rs", "--json"],
        ])
        self.assertEqual(self.berth_calls()[-1]["session"], work_name.legacy_work_name(DIRECTOR, "15"))

    def test_a_claim_for_a_phase_that_holds_its_reservation_runs_no_berth_check(self) -> None:
        self.hold_phase()
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.FILES_FILE).write_text(
            "src/lib.rs\n")
        self.answer(envelope("timed_out", "cargo-berth check did not answer"))
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output):
            code = phase_reservation.main(["claim", "--session-dir", str(self.session_dir), "--phase", "15",
                                           "--repo", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", output.getvalue())
        self.assert_held_without_a_check()

    def test_a_check_waits_ninety_seconds_for_berth(self) -> None:
        self.recorder_phases("15")
        phase = phase_reservation.open_phases(self.session_dir)[0]
        timeouts: list[object] = []
        run = subprocess.run

        def stop_berth(argv: list[str], **options: object) -> object:
            if argv[0] != "cargo-berth":
                return run(argv, **options)  # pyright: ignore[reportCallIssue, reportArgumentType, reportUnknownVariableType]
            timeouts.append(options["timeout"])
            raise subprocess.TimeoutExpired(argv, 90)

        with mock.patch.object(subprocess, "run", side_effect=stop_berth):
            answer = phase_reservation.phase_check(self.repo, ["src/lib.rs"], DIRECTOR, phase)
        self.assertEqual((answer.status, timeouts), ("timed_out", [90]))

    def assert_named_adhoc_claim(self) -> None:
        directory, = (self.session_dir / phase_reservation.PHASES_DIR).glob(phase_reservation.EDIT_WORK_PREFIX + "*")
        name = work_name.read_work_name(directory)
        self.assertTrue(name.startswith("design-unit."))
        self.assertTrue(work_name.has_start_time(name))
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        head = phase_reservation.commit_id(self.repo, "HEAD")
        self.assertEqual(self.berth_calls(), [
            {"argv": ["claim", "--target", "main", "--head", head, "--path", "file:src/lib.rs", "--json"],
             "cwd": str(self.repo), "session": name},
            {"argv": ["check", "--path", "file:src/lib.rs", "--json"],
             "cwd": str(self.repo), "session": name},
        ])

    def test_a_recorder_phase_never_enrolled_checks_under_named_adhoc_work(self) -> None:
        # FinalGate's `final` phase starts with no reservation: no state file and no berth mapping.
        self.recorder_phases("final")
        directory = phase_reservation.phase_directory(self.session_dir, "final")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        # Once berth maps the phase's own session, the missing state file is a lost record.
        self.map_phase_session("final")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertTrue(result.stdout, "the ad hoc claim cannot mask the lost record")
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(phase_reservation.repair_command(self.session_dir, "final", self.repo),
                      output["permissionDecisionReason"])
        self.assert_named_adhoc_claim()

    def test_an_unreadable_recorder_state_checks_the_held_phases_without_a_traceback(self) -> None:
        state = self.session_dir / "progress_history_state.json"
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        for content in ("not JSON", "[1]", "\udcff"):
            with self.subTest(content=content):
                _ = state.write_bytes(content.encode("utf-8", "surrogateescape"))
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.berth_calls()[-1]["session"], work_name.legacy_work_name(DIRECTOR, "15"))
                self.assertEqual(self.state()["kind"], "active")

    def test_a_checkpoint_released_phase_does_not_own_edits_during_plan_review(self) -> None:
        self.open_second_phase()
        self.recorder_phases("15", "16")
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = phase_reservation.record_active(directory, phase_reservation.Acquisition(RESERVATION, RUN, HEAD))
        phase_reservation.committed(directory, HEAD)
        self.assertTrue(phase_reservation.clear(directory, HEAD))
        # Phase 16 alone owns both the released phase's old file and an unlisted new file.
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Add File: docs/new.md"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "16")])
        self.assertEqual(self.state(phase="16")["kind"], "active")
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_reading_open_phases_starts_no_process(self) -> None:
        self.recorder_phases("15")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("process started")):
            phases = phase_reservation.open_phases(self.session_dir)
        self.assertEqual([phase.phase for phase in phases], ["15"])

    def test_a_lone_open_phase_owns_paths_once_listed_by_finished_phases(self) -> None:
        self.open_second_phase()
        directory = phase_reservation.phase_directory(self.session_dir, "16")
        (directory / phase_reservation.STATE_FILE).unlink()
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/other.rs\n")
        self.recorder_phases("15")
        result = self.hook(patch_text("*** Add File: src/other.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "15")])
        self.assertEqual(self.state()["kind"], "active")
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_between_phases_a_finished_directory_is_not_a_lost_record(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        (directory / phase_reservation.STATE_FILE).unlink()
        self.recorder_phases()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_a_lone_open_phase_with_a_lost_record_owns_unlisted_paths(self) -> None:
        self.open_second_phase()
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        (directory / phase_reservation.STATE_FILE).unlink()
        finished = phase_reservation.phase_directory(self.session_dir, "16")
        (finished / phase_reservation.STATE_FILE).unlink()
        self.recorder_phases("15")
        self.map_phase_session("15")
        result = self.hook(patch_text("*** Add File: src/other.rs"))
        self.assertTrue(result.stdout, "the lost record must refuse the edit")
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(phase_reservation.repair_command(self.session_dir, "15", self.repo),
                      output["permissionDecisionReason"])
        self.assertNotIn("--phase 16", output["permissionDecisionReason"])
        self.assertEqual(self.berth_calls(), [])

    def test_a_missing_phase_record_refuses_with_the_ledger_repair_command(self) -> None:
        for sibling_open in (False, True):
            with self.subTest(sibling_open=sibling_open):
                _ = self.state(AWAITING)
                if sibling_open:
                    self.open_second_phase()
                self.recorder_phases(*(["15", "16"] if sibling_open else ["15"]))
                self.map_phase_session("15")
                directory = phase_reservation.phase_directory(self.session_dir, "15")
                (directory / phase_reservation.STATE_FILE).unlink()
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                self.assertEqual(output["permissionDecision"], "deny")
                command = shlex.join(["python3", str(Path(__file__).resolve().parents[1] / "direct" / "phase_reservation.py"), "repair",
                                      "--session-dir", str(self.session_dir), "--phase", "15",
                                      "--repo", str(self.repo)])
                self.assertIn(command, output["permissionDecisionReason"])
                self.assertEqual(self.berth_calls(), [])
                self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_a_completed_phases_files_do_not_block_an_explicit_live_owner(self) -> None:
        self.open_second_phase()
        self.recorder_phases("15")
        directory = phase_reservation.phase_directory(self.session_dir, "16")
        (directory / phase_reservation.STATE_FILE).unlink()
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/lib.rs\n")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state()["kind"], "active")

    def test_patch_paths_names_every_written_deleted_and_moved_path_once(self) -> None:
        patch = patch_text("*** Update File: a.rs", "*** Move to: b.rs", "*** Delete File: c.rs",
                           "*** Add File: a.rs", "*** Update File: d.rs")
        self.assertEqual(phase_reservation.patch_paths(patch), ["a.rs", "b.rs", "c.rs", "d.rs"])

    def test_two_open_phases_each_record_active_from_the_paths_their_files_list_owns(self) -> None:
        self.open_second_phase()
        reservation_16 = "01a13f9c-0000-7000-8000-000000000016"
        self.answer(envelope("clear", acquisition=acquired(reservation_16)))
        result = self.hook(patch_text("*** Add File: src/panels/info.rs", "*** Update File: docs/panels.md"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["check", "src/panels/info.rs", "docs/panels.md", "--json"]])
        self.assertEqual(self.state(), AWAITING)
        self.assertEqual(cast(dict[str, str], self.state(phase="16")["active_phase_reservation"]),
                         {"reservation_id": reservation_16, "coordination_run_id": RUN, "phase": "16",
                          "phase_start_head": HEAD})
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Update File: src/panels/info.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["argv"] for call in self.berth_calls()[1:]],
                         [["check", "src/lib.rs", "--json"], ["check", "src/panels/info.rs", "--json"]])
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["phase"], "15")

    def test_same_path_in_two_worktrees_checks_only_that_worktrees_phase(self) -> None:
        self.open_second_phase()
        other = self.make_phase_worktree("16")
        self.claim_phase_worktree("15", self.repo)
        self.claim_phase_worktree("16", other)
        directory = phase_reservation.phase_directory(self.session_dir, "16")
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/lib.rs\n")
        untouched = (directory / phase_reservation.STATE_FILE).read_bytes()

        first = self.hook(patch_text("*** Update File: src/lib.rs"), cwd=self.repo)

        self.assertEqual((first.returncode, first.stdout), (0, ""), first.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["phase"], "15")
        self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), untouched)
        first_state = self.state()
        reservation_16 = "01a13f9c-0000-7000-8000-000000000016"
        self.answer(envelope("clear", acquisition=acquired(reservation_16)))

        second = self.hook(patch_text("*** Update File: src/lib.rs"), cwd=other)

        self.assertEqual((second.returncode, second.stdout), (0, ""), second.stderr)
        self.assertEqual(self.state(), first_state)
        self.assertEqual(cast(dict[str, str], self.state(phase="16")["active_phase_reservation"]),
                         {"reservation_id": reservation_16, "coordination_run_id": RUN, "phase": "16",
                          "phase_start_head": HEAD})
        self.assertEqual(self.berth_calls(), [
            {"argv": ["check", "src/lib.rs", "--json"], "cwd": str(self.repo), "session": work_name.legacy_work_name(DIRECTOR, "15")},
            {"argv": ["check", "src/lib.rs", "--json"], "cwd": str(other), "session": work_name.legacy_work_name(DIRECTOR, "16")},
        ])

    def test_first_touch_checks_under_the_phase_lock(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        lock_path = directory / (phase_reservation.BASELINE_FILE + ".lock")
        check = phase_reservation.check

        def check_locked(root: Path, paths: list[str], session: str) -> phase_reservation.CheckAnswer:
            with lock_path.open("a") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return check(root, paths, session)

        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
            "command": patch_text("*** Update File: src/lib.rs")}})
        with mock.patch.dict(os.environ, self.environment, clear=True), mock.patch.object(phase_reservation, "check", check_locked):
            self.assertEqual(decide(payload), 0)
        self.assertEqual(self.state()["kind"], phase_reservation.ACTIVE)

    def test_first_touch_refuses_a_checkout_that_moves_after_attribution(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        other = self.make_phase_worktree("15")
        attribute = phase_reservation.attribute

        def move_after_attribution(phases: list[phase_reservation.OpenPhase], paths: list[str], root: Path
                                   ) -> phase_reservation.Attribution | phase_reservation.NoOpenPhaseHere:
            attributed = attribute(phases, paths, root)
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(f"{other}\n")
            return attributed

        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
            "command": patch_text("*** Update File: src/lib.rs")}})
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output), \
                mock.patch.object(phase_reservation, "attribute", side_effect=move_after_attribution):
            self.assertEqual(decide(payload), 0)
        self.assertIn(f"Phase 15 now uses {other}.", output.getvalue())
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state(), AWAITING)

    def test_edit_outside_all_claimed_phase_worktrees_checks_under_named_adhoc_work(self) -> None:
        other = self.make_phase_worktree("15")
        self.claim_phase_worktree("15", other)
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        before = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}

        result = self.hook(patch_text("*** Update File: src/lib.rs"), cwd=self.repo)

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}, before)

    def test_record_active_outside_the_phases_worktree_keeps_its_state(self) -> None:
        other = self.make_phase_worktree("15")
        self.claim_phase_worktree("15", other)
        _ = (self.repo / "src/lib.rs").write_text("fn changed() {}\n")

        code, output = self.backstop()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state(), AWAITING)

    def test_with_two_open_phases_a_path_neither_files_list_owns_is_refused(self) -> None:
        self.open_second_phase()
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Add File: src/other.rs"))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("src/other.rs is in no single open phase's files list (open phases: 15, 16)",
                      output["permissionDecisionReason"])
        self.assertEqual((self.berth_calls(), self.state()), ([], AWAITING))

    def test_a_session_from_before_phase_directories_moves_its_files_into_its_phase(self) -> None:
        shutil.rmtree(self.session_dir / phase_reservation.PHASES_DIR)
        phase = phase_reservation.phase_directory(self.session_dir, "15")
        phase.mkdir(parents=True)
        _ = (phase / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR, "15"))
        _ = (self.session_dir / phase_reservation.STATE_FILE).write_text(json.dumps(AWAITING))
        _ = (self.session_dir / phase_reservation.BASELINE_FILE).write_text(HEAD + "\n")
        _ = (self.session_dir / phase_reservation.BASELINE_STATUS_FILE).write_text("")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)
        self.assertEqual(sorted(path.name for path in phase.iterdir()),
                         [work_name.WORK_NAME_FILE, phase_reservation.STATE_FILE, phase_reservation.BASELINE_FILE,
                          phase_reservation.BASELINE_FILE + ".lock", phase_reservation.BASELINE_STATUS_FILE])
        self.assertEqual(sorted(path.name for path in self.session_dir.iterdir()), [phase_reservation.PHASES_DIR, "progress_history_state.json"])

    def backstop(self, phase: str = "15") -> tuple[int, str]:
        _ = (phase_reservation.phase_directory(self.session_dir, phase) / phase_reservation.BASELINE_FILE).write_text(
            subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True,
                           capture_output=True, text=True).stdout)
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output):
            code = phase_reservation.main(["record-active", "--session-dir", str(self.session_dir),
                                           "--phase", phase, "--repo", str(self.repo)])
        return code, output.getvalue()

    def test_the_backstop_records_active_from_every_change_since_the_baseline(self) -> None:
        code, unchanged = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn("still awaiting first touch", unchanged)
        self.assertEqual(self.berth_calls(), [])
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        _ = (self.repo / "src" / "added.rs").write_text("fn c() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual(self.berth_calls(), [{"argv": ["check", "src/lib.rs", "src/added.rs", "--json"],
                                               "cwd": str(self.repo), "session": work_name.legacy_work_name(DIRECTOR, "15")}])
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["phase"], "15")

    def test_the_backstop_checks_only_the_paths_its_phase_owns(self) -> None:
        self.open_second_phase()
        (self.repo / "src" / "panels").mkdir()
        _ = (self.repo / "src" / "panels" / "info.rs").write_text("fn p() {}\n")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop(phase="16")
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual([call["argv"] for call in self.berth_calls()], [["check", "src/panels/info.rs", "--json"]])
        self.assertEqual((self.state(), self.state(phase="16")["kind"]), (AWAITING, "active"))

    def test_the_backstop_leaves_every_other_state_alone(self) -> None:
        unenrolled: dict[str, object] = {"kind": "repository_not_enrolled", "phase": "15"}
        _ = self.state(unenrolled)
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, output = self.backstop()
        self.assertEqual((code, self.state(), self.berth_calls()), (0, unenrolled, []))
        self.assertIn("repository_not_enrolled; nothing to record", output)

    def board(self, status: str, *, reservation: str = EARLIER) -> None:
        _ = (self.root / "answer.json.board").write_text(json.dumps(
            {"verb": "board", "status": "board_ready", "payload": {"kind": "reservation", "data": {
                "reservation_id": reservation, "lifecycle": {"status": status},
                "race_extent": {"status": "editing", "scopes": [{"kind": "file", "path": "src/lib.rs"}]}}}}))

    def test_the_backstop_keeps_an_active_record_whose_reservation_is_live(self) -> None:
        _ = self.state(ACTIVE_EARLIER)
        self.board("active")
        code, output = self.backstop()
        self.assertEqual((code, self.state()), (0, ACTIVE_EARLIER))
        self.assertIn(f"reservation {EARLIER} is active on the board", output)
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["board", "--reservation", EARLIER, "--json"]])

    def test_the_backstop_moves_a_released_reservation_to_the_phases_live_one(self) -> None:
        _ = self.state(ACTIVE_EARLIER)
        self.board("released")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, output = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}; reservation {EARLIER} is released on the board", output)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)
        self.assertEqual(self.berth_calls()[1]["argv"], ["check", "src/lib.rs", "--json"])

    def test_the_backstop_fails_when_no_live_reservation_replaces_a_released_one(self) -> None:
        _ = self.state(ACTIVE_EARLIER)
        self.board("released")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code, _ = self.backstop()
        self.assertEqual((code, self.state()), (1, ACTIVE_EARLIER))
        self.assertIn(f"reservation {EARLIER} is released on the board, and nothing of this phase changed",
                      errors.getvalue())

    def test_the_backstop_fails_on_a_refused_check(self) -> None:
        self.answer(envelope("blocked_by_overlap", "held elsewhere"))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code, _ = self.backstop()
        self.assertEqual(code, 1)
        self.assertIn("answered blocked_by_overlap: held elsewhere", errors.getvalue())
        self.assertEqual(self.state(), AWAITING)


if __name__ == "__main__":
    _ = unittest.main()
